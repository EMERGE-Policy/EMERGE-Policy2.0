"""Measure completed actions for connected operators, without requesting or issuing an action.

The simulation appends one record per arm after publishing the shared closing snapshot. Read
that stream incrementally, including actions that finished while this process was starting.
An arm's latest action, its current holder and the latest camera image can all have changed by
the time a comparison runs. Only the sender and snapshot ticks on the record identify the pair.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from robot import RobotClient, RobotError, body_names
from robot.base.protocol.actions import Action, Status
from robot.base.protocol.paths import body_dir, history_path, robot_dir

from emerge.exceptions import NodeError
from emerge.graph.messages import Ref
from emerge.graph.node import Node, NodeContext, Outcome
from emerge.nodes.before_after.vision import compare_view

logger = logging.getLogger(__name__)

# A RoboDojo X5 closes on air at about 0.19. Only a command below that stop tests for contact.
_EMPTY_LIMIT = 0.20
# Minimum increase in body Z to start checking whether a contacted surface follows a lift.
_LIFT_METRES = 0.02


@dataclass(frozen=True, slots=True)
class _Contact:
    """The latest contiguous tick and the fixed reference for the whole grasp."""

    tick: int
    reference_tick: int
    pose: list[float]
    raised: bool


@dataclass(frozen=True, slots=True)
class _Pair:
    body: str
    arm: str
    action: Action


def _new_pairs(session_dir: Path, run_id: str, operators: set[str], offsets: dict[str, int]) -> list[_Pair]:
    """Consume complete lines only. The last line may still be in the simulation's write buffer."""
    pairs = []
    for body in body_names(session_dir):
        path = history_path(body_dir(robot_dir(session_dir), body))
        if not path.is_file():
            continue
        with path.open("rb") as stream:
            stream.seek(offsets.get(body, 0))
            for line in stream:
                if not line.endswith(b"\n"):
                    break
                offsets[body] = stream.tell()
                try:
                    record = json.loads(line)
                    action = Action.from_json(record)
                    arm = record["arm"]
                except (ValueError, KeyError, RobotError) as error:
                    logger.warning("skipping unreadable action in %s: %s", path, error)
                    continue
                if action.run != run_id or action.node not in operators or action.unfinished:
                    continue
                if action.before_tick is not None and action.after_tick is not None:
                    pairs.append(_Pair(body, arm, action))
    return pairs


def _motion(start: list[float], end: list[float]) -> tuple[float, float]:
    """Straight-line distance in cm and shortest rotation in degrees for body-frame poses."""
    a, b = np.asarray(start), np.asarray(end)
    qa, qb = a[3:], b[3:]
    cosine = abs(qa @ qb) / (np.linalg.norm(qa) * np.linalg.norm(qb))
    return float(100 * np.linalg.norm(a[:3] - b[:3])), float(np.degrees(2 * np.arccos(min(1.0, cosine))))


def _compare(
    session_dir: Path, pair: _Pair, output: Path, contacts: dict[tuple[str, str, str], _Contact] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Read exactly the recorded snapshots. Keep state measurements even if no view can be compared."""
    arm, action = pair.arm, pair.action
    robot = RobotClient(session_dir, pair.body)
    first, last = action.before_tick, action.after_tick
    assert first is not None and last is not None and action.node is not None
    data: dict[str, Any] = {
        "body": pair.body, "arm": arm, "action_id": action.id, "before_tick": first, "after_tick": last,
        "status": action.status.value,
    }
    label = f"{action.action_type} on {pair.body}/{arm}, ticks {first} -> {last}"
    key = (pair.body, arm, action.node)
    prior = contacts.pop(key, None) if contacts is not None else None
    before, after = robot.read_state(first), robot.read_state(last)
    if before is None or after is None or arm not in before["arms"] or arm not in after["arms"]:
        return f"{label}: missing arm state, comparison unavailable.", data

    old, new = before["arms"][arm], after["arms"][arm]
    start, end = old["ee_pose"], new["ee_pose"]
    distance, angle = _motion(start, end)
    grip = "not assessed"
    command = action.parameters.get("gripper")
    completed = action.status == Status.COMPLETED
    sets_gripper = action.action_type in ("set_gripper", "move_ee", "move_joints")
    if completed and sets_gripper and command is not None and command <= _EMPTY_LIMIT:
        grip = "possible contact" if new["gripper"] > _EMPTY_LIMIT else "likely empty"
    data.update(distance_cm=round(distance, 3), rotation_deg=round(angle, 2),
                gripper_before=old["gripper"], gripper_after=new["gripper"], grip=grip)
    text = (f"{label}: moved {distance:.2f} cm, rotated {angle:.1f} deg, "
            f"opening {old['gripper']:.2f} -> {new['gripper']:.2f} ({grip}).")
    if completed and action.action_type == "move_ee":
        gap, turn = _motion(end, action.parameters["pose"])
        data.update(target_error_cm=round(gap, 3), target_error_deg=round(turn, 2))
        text += f" Target error {gap:.2f} cm, {turn:.1f} deg."
    elif not completed:
        text += f" Failed action: {action.result}"

    # A lift often follows a separate close. Never carry contact across a gap or an explicit release.
    if prior is not None and (prior.tick != first or old["gripper"] <= _EMPTY_LIMIT):
        prior = None
    contact = completed and (grip == "possible contact" or (prior is not None and command is None))
    # A combined close-and-lift only has a pre-lift image at the start of the action.
    if prior is not None:
        reference, pose = prior.reference_tick, prior.pose
    elif end[2] > start[2]:
        reference, pose = first, start
    else:
        reference, pose = last, end
    raised = prior is not None and prior.raised
    rise = end[2] - pose[2]
    lift: dict[str, Any] | None = None
    if contact and (raised or rise >= _LIFT_METRES - 1e-9):
        lift = {"status": "uncertain", "phase": "after lift" if raised else "lift",
                "reference_tick": reference, "rise_cm": round(100 * rise, 3)}
        data["lift"] = lift
    previous, current = robot.read_observation(first), robot.read_observation(last)
    if previous is None or current is None:
        view = "Missing observation, object change unknown."
    else:
        output.parent.mkdir(parents=True, exist_ok=True)
        view = compare_view(session_dir, previous, current, start, end, output,
                            lift=lift if reference == first else None)
    # Keep the annotated pair local to the action. Only the lift residual spans several actions.
    if lift is not None and reference != first and current is not None:
        anchor = robot.read_observation(reference)
        if anchor is not None:
            compare_view(session_dir, anchor, current, pose, end, None, lift=lift)
    if lift is not None:
        if new["gripper"] <= _EMPTY_LIMIT:
            lift["status"] = "possible slip or missed grasp"
        text += f" Lift from tick {reference} ({rise * 100:+.2f} cm): {lift['status']} (visual cue only)."
        # A missed initial lift can be checked again as the arm rises. A slip ends a confirmed hold.
        contact = lift["status"] == "follows" or (
            not raised and "residual_cm" in lift and new["gripper"] > _EMPTY_LIMIT
        )
        raised = lift["status"] == "follows"
    if contacts is not None and contact:
        contacts[key] = _Contact(last, reference, pose, raised)
    return f"{text} {view}", data


class BeforeAfterNode(Node):
    """A read-only worker that routes each comparison to the operator that sent the action."""

    name = "before_after"
    description = (
        "Connect to robot_agent nodes from the start. Automatically compares each operator's own actions in "
        "this run, sending measured motion, move_ee target error, finger readings and local scene changes with "
        "paired views when available. Contact and lift consistency are only clues. Takes no requests, "
        "uses no model, moves nothing and ends when all connected operators have ended."
    )
    outcomes = ("done",)
    reads = (("robot", "Completed actions and the matching state and camera snapshots."),)

    async def run(self, ctx: NodeContext) -> Outcome:
        offsets: dict[str, int] = {}
        contacts: dict[tuple[str, str, str], _Contact] = {}
        sent = 0
        while await ctx.wait_for_run_permission():
            operators = {p.node for p in ctx.peers() if p.type == "robot_agent" and p.state != "ended"}
            if not operators:
                break
            await ctx.take_messages()
            pairs = await asyncio.to_thread(_new_pairs, ctx.session_dir, ctx.run_id, operators, offsets)
            for pair in pairs:
                if not await ctx.wait_for_run_permission():
                    return Outcome("done", "stopped")
                action = pair.action
                assert action.node is not None
                ref = Ref(producer=ctx.node_id, producer_instance=ctx.instance_id, folder="comparisons", key=action.id)
                output = ctx.ref_dir(ref) / "comparison.png"
                text, data = await asyncio.to_thread(_compare, ctx.session_dir, pair, output, contacts)
                try:
                    await ctx.send_message(action.node, text=text, data=data, refs=[ref] if output.is_file() else [])
                except NodeError:
                    # The operator may have ended while its image was being drawn.
                    continue
                sent += 1
            await ctx.wait_for_message(timeout=0.1)
        return Outcome("done", f"sent {sent} comparison(s)")
