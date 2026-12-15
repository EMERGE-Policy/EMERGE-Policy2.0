"""The coding node: one read-only author for a connected robot agent.

Requests share a conversation. A draft is checked on the current snapshot and, if supplied,
the last trial. A delivery is a versioned reference, never a command to the robot.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw
from robot import RobotClient, RobotError, body_names
from robot.base.protocol.frames import pose_matrix

from emerge.agent.context import Compactor, ContextBuilder, RequestBuilder
from emerge.agent.loop import AgentLoop
from emerge.agent.messages import History
from emerge.agent.middleware import CompactionMiddleware, MiddlewareChain, PromptCacheKey
from emerge.agent.skills import SkillStore, make_use_skill_tool
from emerge.agent.state import TurnContext, TurnLimits
from emerge.agent.tool import Toolset, tool
from emerge.exceptions import NodeError, StopRequested, ToolError
from emerge.graph.messages import NodeMessage, Ref
from emerge.graph.node import Node, NodeContext, Outcome
from emerge.models.types import Message
from emerge.nodes.coding.evidence import grip_evidence
from emerge.nodes.coding.program import (
    Case, Program, Reading, Request, Step, Trial, change_grip_check, compile_steps, replay,
)
from emerge.nodes.deps import NodeAgentDeps
from emerge.nodes.grasp_preview.gripper import Gripper
from emerge.tools_library import robot as library

_HERE = Path(__file__).resolve().parent


class Author(NodeAgentDeps):
    """The draft under review and the versions this author delivered to its peer."""

    def __init__(self, node: NodeContext) -> None:
        super().__init__(node)
        self.versions: dict[str, Program] = {}
        self.request: Request
        self.message: NodeMessage
        self.cases: dict[str, dict[int, Case]] = {}
        self.draft: Program | None = None
        self.delivery: str = ""

    def begin(self, message: NodeMessage) -> Message:
        """Bind a revision to the previous delivery before the model gets a turn."""
        request = Request.model_validate(message.data)
        if request.body not in body_names(self.session_dir):
            raise ToolError(f"unknown body {request.body!r}, choose one from list_bodies")
        last = self.versions.get(request.name)
        if request.previous != (last.version if last else 0):
            raise ToolError(f"wrong parent for {request.name!r}, use version {last.version if last else 0}")
        if last and (last.recipient, last.request.body, last.request.arm) != (message.sender, request.body, request.arm):
            raise ToolError("a revision must keep its operator, body and arm")
        self.request, self.message = request, message
        self.draft, self.delivery = None, ""
        text = f"[Request {message.seq} from {message.sender}]\n{request.model_dump_json()}\n{message.text}"
        if last:
            text += f"\nPrevious source:\n{last.source}"
        if bool(message.refs) != (request.check is not None) or len(message.refs) > 1:
            raise ToolError("a decision check needs one previous trial, sent with request_revision")
        if message.refs:
            ref, = message.refs
            if last is None or ref.producer != message.sender or ref.folder != "trials" or ref.key != last.key:
                raise ToolError("the trial does not belong to the previous delivery")
            trial = Trial.model_validate_json((self.node.ref_dir(ref) / "trial.json").read_bytes())
            trial.validate_for(last, request.check)
            self.cases.setdefault(request.name, {})[last.version] = Case(
                version=last.version, check=request.check, trial=trial
            )
            text += "\nRecorded actions and observations:\n" + trial.model_dump_json()
            steps = compile_steps(last.source, last.request, {"set_gripper", "move_ee", "stay"})
            evidence = grip_evidence(steps, self.cases[request.name].values())
            if evidence:
                text += "\nRecorded grip constraints (1-based expanded action): " + json.dumps(evidence)
        robot = RobotClient(self.session_dir, request.body)
        state = Reading.from_state(robot.read_state(), request.arm)
        observation = robot.read_observation(state.tick)
        if not observation:
            raise ToolError(f"no observation at tick {state.tick}")
        text += f"\nCurrent arm:\n{state.model_dump_json()}"
        images = [Path(c["image"]).relative_to(self.session_dir).as_posix() for c in observation["cameras"].values()]
        return Message.user(text, images=images)


@tool
def dry_run(ctx: TurnContext[Author], source: str) -> str:
    """Write and check a draft for this request. Reads the current state and sends nothing. Declares future
    checks unobserved. Each recorded trial compares only its identical action prefix. A missed decision
    discards the draft. A new call replaces it. Inconclusive observations must be tested again.

    Args:
        source: Up to eight actions, one Python call per line. grip(command, low, high) takes 0..1 and checks
            the measured opening in [low, high]. move("target", cm, degrees) takes a pose name in the request
            and maximum errors in (0,5] cm and (0,30] degrees. stay(steps) waits 1..10 ticks. Only positional
            literals. One level of for _ in range(n) is allowed with n from 1 to 3. No other Python.
    """
    return _check_draft(ctx.deps, source)


@tool
def revise_grip(ctx: TurnContext[Author], after: int, low: float, high: float) -> str:
    """Change only one opening check of the previous version and dry-run the result. The sequence of
    actions, targets and every other check are preserved. Use when only the decision after closing is wrong.

    Args:
        after: The grip step to correct, counting from 1 after expanding loops.
        low: Smallest acceptable measured opening, inclusive, from 0 to 1.
        high: Largest acceptable measured opening, inclusive, from low to 1.
    """
    deps = ctx.deps
    deps.draft, deps.delivery = None, ""
    previous = deps.versions.get(deps.request.name)
    if previous is None or previous.request.poses != deps.request.poses:
        raise ToolError("a correction needs a previous delivery with the same targets")
    source = change_grip_check(previous.source, previous.request, after, low, high)
    return _check_draft(deps, source)


def _check_draft(deps: Author, source: str) -> str:
    """Whole drafts and single-check corrections must pass the same recorded trials."""
    deps.draft, deps.delivery = None, ""
    request = deps.request
    robot = RobotClient(deps.session_dir, request.body)
    before = Reading.from_state(robot.read_state(), request.arm)
    steps = compile_steps(source, request, set(robot.read_body()["actions"]))
    reviews = tuple(case.review(steps) for case in deps.cases.get(request.name, {}).values())
    candidate = Program(request=request, version=request.previous + 1, recipient=deps.message.sender,
                        run=deps.run_id, request_seq=deps.message.seq, before=before, source=source, reviews=reviews)
    report = {"version": candidate.version, "tick": before.tick, "sent": 0, "source": source,
              "planned": [step.model_dump() for step in steps], "live": replay(steps, []).model_dump()}
    name, camera = _camera(robot, before.tick)
    report["snapshot"] = {"camera": name, "targets": _targets(steps, camera)}
    report["previous_trials"] = [review.model_dump() for review in reviews]
    if reviews:
        report["grip_evidence"] = grip_evidence(steps, deps.cases[request.name].values())
    if any(review.expectation == "missed" for review in reviews):
        report["blocked"] = "the requested decision was not fixed, revise the draft"
    else:
        deps.draft = candidate
    return json.dumps(report)


@tool
def deliver_program(ctx: TurnContext[Author], summary: str) -> str:
    """Deliver the last successfully checked draft and close this request. Does not execute the program.

    Args:
        summary: What was checked, why the guards fit and what still needs a live observation.
    """
    deps = ctx.deps
    program = deps.draft
    if program is None:
        raise ToolError("dry-run a valid draft first")
    robot = RobotClient(deps.session_dir, program.request.body)
    if Reading.from_state(robot.read_state(), program.request.arm) != program.before:
        raise ToolError("the snapshot changed, inspect it and dry-run again")
    if not summary.strip():
        raise ToolError("describe the checks and remaining uncertainty")
    deps.delivery = summary
    return "ready for the operator"


def _camera(robot: RobotClient, tick: int) -> tuple[str, dict[str, Any]]:
    """Use the same camera for the snapshot measurements and the operator's preview."""
    observation = robot.read_observation(tick)
    if not observation or observation["tick"] != tick or not observation["cameras"]:
        raise ToolError(f"no camera for tick {tick}")
    cameras = observation["cameras"]
    name = "cam_head" if "cam_head" in cameras else next(iter(cameras))
    return name, cameras[name]


def _targets(steps: tuple[Step, ...], camera: dict[str, Any]) -> list[dict[str, Any]]:
    """Compare each target to the visible surface on that ray. This is not a prediction of contact."""
    with Image.open(camera["image"]) as image:
        width, height = image.size
    depth = None
    if camera["depth"]:
        with np.load(camera["depth"], allow_pickle=False) as archive:
            depth = archive["depth"]
        if depth.shape != (height, width):
            raise ToolError("colour and depth sizes differ, inspect the camera")
    projection = np.asarray(camera["intrinsics"]) @ np.linalg.inv(camera["extrinsics"])[:3]
    targets = []
    for index, step in enumerate(steps, 1):
        if step.kind != "move_ee":
            continue
        u, v, z = projection @ [*step.parameters["pose"][:3], 1.]
        entry = {"step": index, "pixel": None, "target_depth_m": float(z), "observed_depth_m": None}
        if z > 0 and 0 <= u / z < width and 0 <= v / z < height:
            x, y = min(width - 1, round(u / z)), min(height - 1, round(v / z))
            entry["pixel"] = [x, y]
            if depth is not None and np.isfinite(depth[y, x]) and depth[y, x] > 0:
                entry["observed_depth_m"] = float(depth[y, x])
        targets.append(entry)
    return targets


def _write_delivery(ctx: NodeContext, program: Program) -> Ref:
    """Save the checked source and a preview of the program at its original snapshot."""
    ref = Ref(producer=ctx.node_id, producer_instance=ctx.instance_id, folder="programs", key=program.key)
    folder = ctx.ref_dir(ref)
    robot = RobotClient(ctx.session_dir, program.request.body)
    _, camera = _camera(robot, program.before.tick)
    body = robot.read_body()
    steps = compile_steps(program.source, program.request, set(body["actions"]))
    preview = _preview(program.before, steps, camera, body["grippers"][program.request.arm])
    folder.mkdir(parents=True, exist_ok=False)
    (folder / "program.json").write_bytes(program.model_dump_json().encode())
    preview.save(folder / "preview.png")
    return ref


def _preview(before: Reading, steps: tuple[Step, ...], camera: dict, parts: list[dict]) -> Image.Image:
    """Project only commanded waypoints. Show the open mesh at the first planned close, never a predicted result."""
    with Image.open(camera["image"]) as image:
        preview = image.convert("RGB")
    inverse = np.linalg.inv(camera["extrinsics"])
    intrinsics = np.asarray(camera["intrinsics"])
    pose = before.ee_pose
    opening = before.gripper
    contact = None
    for step in steps:
        if step.kind == "move_ee":
            pose = step.parameters["pose"]
        if step.kind == "set_gripper":
            target = step.parameters["gripper"]
            if target < opening and contact is None:
                contact = inverse @ pose_matrix(pose)
            opening = target
    label = f"PLAN ONLY   tick {before.tick}"
    if contact is not None and contact[2, 3] > 0 and parts and camera["depth"]:
        gripper = Gripper(parts, 1.)
        with np.load(camera["depth"], allow_pickle=False) as archive:
            drawn = gripper.draw(np.asarray(preview), archive["depth"], intrinsics, contact)
        preview = Image.fromarray(drawn)
        label += "   open mesh at close"
    draw = ImageDraw.Draw(preview)
    draw.text((6, 5), label, fill="white", stroke_width=2, stroke_fill="black")
    for point in _targets(steps, camera):
        if point["pixel"] is None:
            continue
        x, y = point["pixel"]
        draw.ellipse((x - 4, y - 4, x + 4, y + 4), outline="cyan", width=2)
        draw.text((x + 5, y), str(point["step"]), fill="white", stroke_width=1, stroke_fill="black")
    return preview


class CodingNode(Node):
    name = "coding"
    description = (
        "Writes one checked, versioned action segment on request for one connected robot_agent. Start both "
        "together. The author can inspect cameras, state and skills but never holds arms or sends actions. "
        "The operator reviews its preview and decides whether to execute, revise or proceed manually. "
        "Ends with done when its peer ends."
    )
    acts_on_environment = False
    outcomes = ("done",)
    Request = Request

    async def run(self, ctx: NodeContext) -> Outcome:
        deps = Author(ctx)
        history = History()
        skill = make_use_skill_tool(SkillStore(_HERE.parent / "robot_agent" / "skills"))
        tools = Toolset([library.list_bodies, library.read_state, library.read_observation, library.locate_pixels,
                         library.read_camera_geometry, *([skill] if skill else []), dry_run, revise_grip, deliver_program])
        context = ContextBuilder([(_HERE / "prompts/system.md").read_text(encoding="utf-8")], global_memory=lambda: None)
        client = ctx.get_model_client()
        builder = RequestBuilder(context, history, tools.specs())
        compactor = Compactor(client, context, tools, ctx.config.agent.compaction, task_memory=None)
        loop = AgentLoop(client, tools, builder, history, MiddlewareChain([
            PromptCacheKey(deps.cache_key), CompactionMiddleware(compactor, history, builder, callbacks=ctx.emitter)
        ]), TurnLimits(max_iterations=8, max_tool_calls=16), callbacks=ctx.emitter)

        async def boundary(_: TurnContext) -> None:
            if not await ctx.wait_for_run_permission():
                raise StopRequested("stop requested")
            if deps.delivery:
                loop.close_turn()

        async for message in ctx.iter_messages():
            refs = []
            try:
                operators = [peer.node for peer in ctx.peers() if peer.type == "robot_agent" and peer.state != "ended"]
                if operators != [message.sender]:
                    raise ToolError("connect one live robot_agent to this author")
                first = deps.begin(message)
                turn_ctx = TurnContext.create(ctx.session_dir, deps=deps, run_id=ctx.run_id)
                turn = asyncio.create_task(loop.run_turn(first, turn_ctx, boundary_hook=boundary))
                try:
                    while not turn.done():
                        await asyncio.wait({turn}, timeout=0.2)
                        if not turn.done() and not await ctx.wait_for_run_permission():
                            raise StopRequested("stop requested while writing a program")
                    result = turn.result()
                finally:
                    if not turn.done():
                        turn.cancel()
                        await asyncio.gather(turn, return_exceptions=True)
                program = deps.draft
                if not deps.delivery or program is None:
                    raise ToolError(f"author ended without a delivery ({result.finish_reason})")
                refs = [_write_delivery(ctx, program)]
                text = (f"Program {program.request.name} v{program.version}, tick {program.before.tick}, "
                        f"digest {program.digest[:12]}. Preview only. {deps.delivery}\n"
                        f"Body {program.request.body}, arm {program.request.arm}. "
                        f"Targets in body frame: {json.dumps(program.request.poses)}\n{program.source}")
                for review in program.reviews:
                    text += f"\nPrevious trial v{review.version} ({review.expectation}): "
                    text += review.decision.model_dump_json()
            except (ToolError, RobotError, OSError, ValueError, np.linalg.LinAlgError) as error:
                text = f"No delivery for request {message.seq}: {error}"
                refs = []
            try:
                await ctx.send_message(message.sender, text=text, refs=refs)
            except NodeError:
                # The operator may have ended while the author was writing.
                continue
            if refs:
                deps.versions[program.request.name] = program
        return Outcome("done", f"delivered {sum(p.version for p in deps.versions.values())} program version(s)")
