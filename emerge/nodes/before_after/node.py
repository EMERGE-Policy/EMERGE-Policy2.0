"""Read completed executions off one body and return evidence to each action's sender.

A snapshot's execution links to the previous published snapshot, even when an action took
many ticks. Follow those links backwards after a slow comparison, then deliver oldest first.
No operator tool call, arm hold, model call or simulation score is involved.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zipfile import BadZipFile

import numpy as np
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field

from emerge.exceptions import NodeError
from emerge.graph.messages import Ref
from emerge.graph.node import Node, NodeContext, Outcome
from emerge.nodes.before_after.motion import Motion, measure
from emerge.nodes.before_after.render import plate
from emerge.nodes.before_after.vision import Evidence, track, view
from robot import RobotClient, body_names

logger = logging.getLogger(__name__)

# Seconds between looks at the state marker when nothing new is ready.
_POLL = 0.1


@dataclass(frozen=True, slots=True)
class Step:
    """One arm's command and the two published ticks bracketing it."""

    before: int
    after: int
    arm: str
    action: dict[str, Any]


def pending(robot: RobotClient, cursor: int, run: str) -> tuple[int, list[Step]]:
    """Catch up through the latest publication without guessing missing ticks or crossing a reset."""
    state = robot.read_state()
    if state is None or state["tick"] <= cursor:
        return cursor, []
    tick = state["tick"]
    batches = []
    while tick > cursor:
        record = robot.read_execution(tick)
        if record is None:
            break
        before = record["before_tick"]
        if not 0 <= before < tick:
            raise NodeError(f"invalid preceding tick {before!r} for tick {tick}")
        batches.append([Step(before, tick, arm, action) for arm, action in record["actions"].items()
                        if action["run"] == run and action["sender"]])
        tick = before
    return state["tick"], [step for batch in reversed(batches) for step in batch]


def _visual(
    robot: RobotClient, step: Step, states: list[dict[str, Any]], description: dict[str, Any], motion: Motion
) -> tuple[str | None, Evidence, Image.Image | None]:
    """Prefer a fixed RGB-D camera. Keep an annotated pair even when only RGB is available."""
    ticks = step.before, step.after
    observations = []
    for tick in ticks:
        observation = robot.read_observation(tick)
        if observation is None or observation["tick"] != tick:
            return None, Evidence(reason="missing or mismatched observation"), None
        observations.append(observation["cameras"])
    a, b = observations
    choices = []
    for name in a.keys() & b.keys():
        fixed = all(np.allclose(a[name][key], b[name][key], atol=1e-6, rtol=0) for key in ("intrinsics", "extrinsics"))
        depth = all(cam[name]["depth"] and Path(cam[name]["depth"]).is_file() for cam in observations)
        choices.append((fixed, depth, name == "cam_head", name))
    reason = "no common camera"
    for fixed, _, _, name in sorted(choices, reverse=True):
        try:
            first, last = (view(cam[name], state, description["grippers"], step.arm)
                           for cam, state in zip(observations, states))
        except (OSError, ValueError, KeyError, BadZipFile, np.linalg.LinAlgError) as exc:
            logger.warning("cannot read %s at %s: %s", name, ticks, exc)
            reason = "unreadable camera data"
            continue
        if first.rgb.shape != last.rgb.shape:
            reason = "image size changed"
            continue
        if fixed:
            start, end = (np.asarray(state[step.arm]["ee_pose"][:3]) for state in states)
            evidence, points = track(first, last, start, end)
        else:
            evidence, points = Evidence(reason="camera geometry changed"), None
        return name, evidence, plate((first, last), ticks, name, fixed, motion, evidence, points)
    return None, Evidence(reason=reason), None


class Comparison(BaseModel):
    """The durable, unrounded record behind the two-sentence note and optional image."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    body: str
    arm: str
    before_tick: int
    after_tick: int
    action_id: str
    action_type: str
    status: str
    motion: Motion
    camera: str | None
    surface: Evidence

    def note(self) -> str:
        """Units and source ticks stay with the measurements even when no image could be made."""
        m, s = self.motion, self.surface
        residual = ""
        if m.position_error_cm is not None:
            residual = f", goal error {m.position_error_cm:.2f} cm / {m.rotation_error_deg:.1f} deg"
        elif m.max_joint_error_deg is not None:
            residual = f", largest joint error {m.max_joint_error_deg:.1f} deg"
        surface = (f"{s.state.replace('_', '-')} ~{s.distance_cm:.2f} cm" if s.distance_cm is not None
                   else f"unknown ({s.reason})")
        return (
            f"[{self.body}/{self.arm} ticks {self.before_tick} -> {self.after_tick}, {self.action_type} {self.status}] "
            f"Gripper moved {m.distance_cm:.2f} cm / {m.angle_deg:.1f} deg{residual}. "
            f"Opening {m.opening_before:.3f} -> {m.opening_after:.3f} (close: {m.close.replace('_', ' ')}), "
            f"local surface {surface}."
        )


def compare(robot: RobotClient, step: Step, folder: Path, empty_limit: float | None = None) -> Comparison:
    """Write one immutable comparison in a fresh ref folder. State alone suffices for arm measurements."""
    states = []
    for tick in (step.before, step.after):
        state = robot.read_state(tick)
        if state is None or state["tick"] != tick or step.arm not in state["arms"]:
            raise NodeError(f"no matching state for arm {step.arm!r} at tick {tick}")
        states.append(state["arms"])
    description = robot.read_body()
    # RoboDojo's X5 fingers meet near 0.19. Other grippers require their own calibration.
    if empty_limit is None and "ARX X5" in description["arms"][step.arm]:
        empty_limit = 0.20
    motion = measure(states[0][step.arm], states[1][step.arm], step.action, empty_limit)
    camera, surface, image = _visual(robot, step, states, description, motion)
    result = Comparison(
        body=robot.body, arm=step.arm, before_tick=step.before, after_tick=step.after,
        action_id=step.action["id"], action_type=step.action["action_type"], status=step.action["status"],
        motion=motion, camera=camera, surface=surface,
    )
    folder.mkdir(parents=True)
    if image is not None:
        image.save(folder / "comparison.png")
    (folder / "metrics.json").write_text(result.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return result


class BeforeAfterNode(Node):
    """Observe one body while connected operators work, sending each only its own measurements."""

    name = "before_after"
    description = (
        "Connect to a robot_agent working with this body. After its actions, automatically send back measured "
        "motion, goal error when available, finger readings and local RGB-D motion with a comparison image. "
        "No request needed. Contact and co-motion are evidence only. Ends when its peers end."
    )
    reads = (("robot", "Published state, executions and camera observations of one body"),)
    outcomes = ("done",)

    class Params(BaseModel):
        model_config = ConfigDict(extra="forbid")

        body: str = Field(min_length=1, description="The body to observe, as listed by list_bodies.")
        empty_limit: float | None = Field(
            default=None, ge=0, le=1, description="Upper empty-close reading. Omit for X5 or an uncalibrated arm."
        )

    async def run(self, ctx: NodeContext) -> Outcome | None:
        assert isinstance(self.params, BeforeAfterNode.Params)
        if self.params.body not in body_names(ctx.session_dir):
            raise NodeError(f"no body {self.params.body!r} to observe")
        robot = RobotClient(ctx.session_dir, self.params.body)
        cursor, sent = -1, 0
        while await ctx.wait_for_run_permission():
            await ctx.take_messages()
            peers = {p.node for p in ctx.peers() if p.state != "ended" and p.type == "robot_agent"}
            if not peers:
                return Outcome("done", f"sent {sent} comparison(s)")
            cursor, steps = await asyncio.to_thread(pending, robot, cursor, ctx.run_id)
            for step in steps:
                sender = step.action["sender"]
                if sender not in peers:
                    continue
                if not await ctx.wait_for_run_permission():
                    return None
                ref = Ref(producer=ctx.node_id, producer_instance=ctx.instance_id,
                          folder="comparisons", key=f"{step.after}-{step.action['id']}")
                try:
                    result = await asyncio.to_thread(compare, robot, step, ctx.ref_dir(ref), self.params.empty_limit)
                    text, refs = result.note(), [ref]
                except (NodeError, ValueError, OSError) as exc:
                    logger.warning("comparison at tick %d: %s", step.after, exc)
                    text, refs = f"Comparison unavailable for {step.arm} at ticks {step.before} -> {step.after}.", []
                if not await ctx.wait_for_run_permission():
                    return None
                try:
                    await ctx.send_message(sender, text=text, refs=refs, data={"action_id": step.action["id"]})
                except NodeError:
                    # A peer may have ended or disconnected while we worked.
                    continue
                sent += 1
            await ctx.wait_for_message(_POLL)
        return None
