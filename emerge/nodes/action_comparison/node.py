"""Watch completed snapshot pairs and return one comparison to each action's sender.

The simulation publishes the snapshots before it appends the action ending. Follow only new endings for
connected senders in this run. An explicit request can compare older snapshots or choose another camera.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, field_validator

from robot import RobotClient, RobotError, body_names
from robot.base.protocol.actions import Action, Status
from robot.base.protocol.paths import body_dir, history_path, robot_dir, snapshot_tick
from emerge.exceptions import NodeError
from emerge.graph.messages import Ref
from emerge.graph.node import Node, NodeContext, Outcome
from emerge.nodes.action_comparison.compare import motion, view

if TYPE_CHECKING:
    from collections.abc import Iterator

    from PIL import Image

# Seconds between checks for newly published action endings.
_POLL = 0.1
# An ARX X5 reads about 0.19 closed on air. Allow for a small measurement error.
_X5_EMPTY = 0.20


class ActionComparisonNode(Node):
    name = "action_comparison"
    description = (
        "Start alongside a connected robot_agent to send it a comparison automatically after each action "
        "with paired snapshots. "
        "Also accepts requests to review past pairs. Reports measured "
        "gripper travel and rotation, move_ee target error, signs of contact after closing and local "
        "visual changes. Uses saved snapshots only, without moving an arm or calling a model. Ends with done "
        "when all connected nodes have ended."
    )
    acts_on_environment = False
    outcomes = ("done",)
    reads = (
        ("actions", "New action endings in each body's history.jsonl, for connected senders of this run."),
        ("snapshots", "The two published arm states and camera observations of each comparison."),
    )

    class Request(BaseModel):
        """New actions are compared automatically. To review a pair again or choose another camera, give two
        images from the same camera bracketing the action. Prefer a fixed camera showing the grasp
        point at both ends. You get a marked pair and measurements. Patch motion can include the fingers and
        does not prove a grasp. Give the command only if it ran."""

        model_config = ConfigDict(extra="forbid")

        body: str = Field(min_length=1, description="Body that took both images.")
        arm: str = Field(min_length=1, description="Arm of that body whose grasp point to compare.")
        before: str = Field(min_length=1, description="Image path from the observation just before the action.")
        after: str = Field(min_length=1, description="Image path from the same camera after the action.")
        target: list[FiniteFloat] | None = Field(
            default=None, min_length=7, max_length=7,
            description="Commanded move_ee pose in the body's frame [x, y, z, qw, qx, qy, qz], metres, if given.",
        )
        gripper: float | None = Field(
            default=None, strict=True, ge=0, le=1,
            description="Commanded gripper opening, 0 for fully closed. Omit if unchanged.",
        )

        @field_validator("target")
        @classmethod
        def _orientation(cls, target: list[float] | None) -> list[float] | None:
            if target is not None and np.linalg.norm(target[3:]) < 1e-6:
                raise ValueError("give a nonzero target quaternion")
            return target

    async def setup(self, ctx: NodeContext) -> None:
        # A new instance watches new endings only. Old pairs remain available by explicit request.
        self._offsets: dict[str, int] = {}
        for body in body_names(ctx.session_dir):
            path = history_path(body_dir(robot_dir(ctx.session_dir), body))
            if path.exists():
                self._offsets[body] = path.stat().st_size

    async def run(self, ctx: NodeContext) -> Outcome:
        sent = 0
        while await ctx.wait_for_run_permission():
            for message in await ctx.take_messages():
                request = self.Request.model_validate(message.data)
                try:
                    result = compare(ctx.session_dir, request)
                except (RobotError, OSError) as error:
                    result = (f"Cannot compare {request.before} and {request.after}: {error}", None)
                sent += await _send(ctx, message.sender, str(message.seq), *result)
            if all(peer.state == "ended" for peer in ctx.peers()):
                break
            for body, arm, ticks, action in self._new_actions(ctx):
                if not await ctx.wait_for_run_permission():
                    return Outcome("done", "stopped")
                sender = action.node
                if sender is None or not any(p.node == sender and p.state == "running" for p in ctx.peers()):
                    continue
                heading = f"{action.action_type} {action.id} ({action.status})"
                try:
                    text, image = _automatic(RobotClient(ctx.session_dir, body), arm, ticks, action)
                except (RobotError, OSError) as error:
                    text, image = f"Cannot compare ticks {ticks}: {error}", None
                sent += await _send(ctx, sender, f"action-{action.id}", f"{heading}. {text}", image)
            await ctx.wait_for_message(_POLL)
        return Outcome("done", f"sent {sent} comparison(s)")

    def _new_actions(self, ctx: NodeContext) -> Iterator[tuple[str, str, tuple[int, int], Action]]:
        """Only advance past complete lines. The simulation appends without taking a reader lock."""
        for body in body_names(ctx.session_dir):
            path = history_path(body_dir(robot_dir(ctx.session_dir), body))
            if not path.exists():
                continue
            with path.open("rb") as stream:
                stream.seek(self._offsets.get(body, 0))
                while (line := stream.readline()).endswith(b"\n"):
                    self._offsets[body] = stream.tell()
                    try:
                        record = json.loads(line)
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        # A process interrupted during a write can leave a damaged line at restart.
                        continue
                    if not isinstance(record, dict) or record.get("run") != ctx.run_id:
                        continue
                    if "before_tick" not in record or "after_tick" not in record:
                        continue
                    yield body, record["arm"], (record["before_tick"], record["after_tick"]), Action.from_json(record)


async def _send(ctx: NodeContext, to: str, key: str, text: str, image: Image.Image | None) -> bool:
    refs = []
    if image is not None:
        ref = Ref(producer=ctx.node_id, producer_instance=ctx.instance_id, folder="comparisons", key=key)
        folder = ctx.ref_dir(ref)
        folder.mkdir(parents=True, exist_ok=True)
        image.save(folder / "comparison.png")
        refs.append(ref)
    try:
        await ctx.send_message(to, text=text, refs=refs)
    except NodeError:
        # The sender may have ended or lost its connection while the comparison was being made.
        return False
    return True


def _automatic(
    client: RobotClient, arm: str, ticks: tuple[int, int], action: Action
) -> tuple[str, Image.Image | None]:
    """Prefer a fixed camera. Ignore parameters of failed commands, which can themselves be invalid."""
    before, after = (client.read_observation(tick) for tick in ticks)
    cameras = []
    if before is not None and after is not None:
        descriptions = client.read_body()["cameras"]
        # Keep a usable pair even if one camera's files are missing.
        for name in sorted(descriptions, key=lambda key: "fixed" not in descriptions[key].lower()):
            pair = [obs["cameras"][name] for obs in (before, after) if name in obs["cameras"]]
            if len(pair) == 2 and all(Path(camera["image"]).is_file() for camera in pair):
                cameras = [{"camera": name, **camera} for camera in pair]
                break
    params = action.parameters if action.status == Status.COMPLETED else {}
    target = params.get("pose") if action.action_type == "move_ee" else None
    # RoboDojo ignores a gripper parameter on stay, go_home and the ego actions.
    gripper = params.get("gripper") if action.action_type in ("set_gripper", "move_ee", "move_joints") else None
    return _measure(client, arm, ticks, cameras, target, gripper)


def compare(session_dir: Path, request: ActionComparisonNode.Request) -> tuple[str, Image.Image | None]:
    """State and visual evidence at the requested ticks, even if newer actions have ended.

    Raises RobotError for a mismatched body, arm, camera, tick order or missing state.
    """
    if request.body not in body_names(session_dir):
        raise RobotError(f"unknown body {request.body!r}")
    client = RobotClient(session_dir, request.body)
    arms = client.read_body()["arms"]
    if request.arm not in arms:
        raise RobotError(f"choose an arm of {request.body!r} from {list(arms)}")
    cameras = [client.read_camera(session_dir / path) for path in (request.before, request.after)]
    if cameras[0]["camera"] != cameras[1]["camera"]:
        raise RobotError("choose images of the same camera")
    start, end = (snapshot_tick(client.folder, Path(camera["image"])) for camera in cameras)
    assert start is not None and end is not None
    if start >= end:
        raise RobotError("choose a later image for 'after'")
    return _measure(client, request.arm, (start, end), cameras, request.target, request.gripper)


def _measure(
    client: RobotClient, arm: str, ticks: tuple[int, int], cameras: list[dict[str, Any]],
    target: list[float] | None, gripper: float | None,
) -> tuple[str, Image.Image | None]:
    start, end = ticks
    states = [client.read_state(tick) for tick in (start, end)]
    if any(state is None or arm not in state["arms"] for state in states):
        raise RobotError(f"missing state for {arm!r} at tick {start} or {end}")
    before, after = (state["arms"][arm] for state in states)
    poses = [before["ee_pose"], after["ee_pose"]]
    travel = motion(*poses)
    camera = cameras[0]["camera"] if cameras else "no common camera"
    text = f"{client.body}/{arm}, {camera} ticks {start} -> {end}: moved {travel}"
    if target is not None:
        text += f", target error {motion(poses[1], target)}"
    reading = after["gripper"]
    text += f", opening {before['gripper']:.3f} -> {reading:.3f}"
    if gripper == 0 and "ARX X5" in client.read_body()["arms"][arm]:
        text += " (likely empty)" if reading <= _X5_EMPTY else " (possible contact, hold unconfirmed)"
    else:
        text += " (grasp unknown)"
    if not cameras:
        return f"{text}. No paired images, object motion unclear.", None
    try:
        evidence, image = view(cameras, poses, (start, end), travel)
    except OSError:
        return f"{text}. Image unavailable, object motion unclear.", None
    return f"{text}. Near the grasp point: {evidence}.", image
