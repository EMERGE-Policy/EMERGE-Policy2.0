# -*- coding: utf-8 -*-
"""The `action_review` node type: what each action changed, worked out from consecutive snapshots of one body.

Place one beside a `robot_agent` working a body and connect them. It needs no requests: it watches the body's
published snapshots under `robot/<body>/obs/`, and whenever a new snapshot appears it compares it with the previous
one. The comparison covers the arms' state changes (translation, turn, error from a commanded pose when there is
one), a closing gripper's reading against the arm's closed-on-nothing value, and a coarse image/depth difference
around the grippers to show whether the scene moved with them. A short text summary and an annotated image of the
after snapshot go to every connected node still running. It makes no model call and moves nothing, and ends with
`done` once every node connected to it has ended.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from robot import RobotClient
from robot.base.protocol.paths import history_dir, observation_path, state_path

from emerge.exceptions import NodeError, StopRequested
from emerge.graph.messages import Ref
from emerge.graph.node import Node, NodeContext, Outcome
from emerge.nodes.action_review.compare import ArmReview, VisualChange, compare_arm, compare_frames
from emerge.nodes.action_review.draw import draw_review

# How often the node looks for a new snapshot, seconds.
_POLL_SECONDS = 0.1
# How long to wait for just-finished actions' results to reach action.json after their snapshot, seconds.
_SETTLE_SECONDS = 0.5
# How often that wait looks again.
_SETTLE_POLL = 0.02
# Changes smaller than these in an arm's state without a new action are not worth a message.
_MOVE_REPORT_CM = 0.05
_TURN_REPORT_DEG = 0.1
_GRIPPER_REPORT = 0.01


class ActionReviewNode(Node):
    name = "action_review"
    description = (
        "Watches one body's snapshots while the robot_agent nodes connected to it work that body. After each new "
        "snapshot it compares it with the previous one and sends every connected node still running a short "
        "message plus an annotated image of the after snapshot: how far each arm's gripper moved and turned, its "
        "error from a commanded pose when the action carried one, whether a closing gripper stopped above or at "
        "the arm's closed-on-nothing reading (something held or an empty close), and where pixels and depths near "
        "the gripper changed in a fixed camera. The visual check is coarse and reports scene change, not what "
        "caused it; judging the result stays with the operating node. It needs no request, makes no model call and "
        "moves nothing. Place one beside a robot_agent working the body, connect the two with the same body as "
        "this node's body, and it ends with done once every node connected to it has ended."
    )
    acts_on_environment = False
    # done: every node connected to it has ended.
    outcomes = ("done",)

    class Params(BaseModel):
        model_config = ConfigDict(extra="forbid")

        body: str = Field(
            min_length=1,
            description=(
                "The body whose snapshots it watches, as list_bodies names it. Its snapshots are the ones after "
                "actions of the connected robot_agent working this body."
            ),
        )
        camera: str | None = Field(
            default=None,
            description=(
                "The camera whose before/after images and depths are compared and annotated. Left out, it uses "
                "the body's fixed camera (not one on a wrist); name one to compare another camera."
            ),
        )

    async def run(self, ctx: NodeContext) -> Outcome:
        assert isinstance(self.params, ActionReviewNode.Params)
        body = self.params.body
        robot = RobotClient(ctx.session_dir, body)
        record = robot.read_body()
        if self.params.camera is not None and self.params.camera not in record["cameras"]:
            raise NodeError(
                f"body {body!r} has no camera {self.params.camera!r}; its cameras are {list(record['cameras'])}"
            )
        arms = tuple(record["arms"])
        descriptions = {arm: str(record["arms"][arm]) for arm in arms}
        last_tick: int | None = None
        last_action_ids: dict[str, str] = {}
        reviewed = 0
        while True:
            if not await ctx.wait_for_run_permission():
                raise StopRequested("stop requested while reviewing snapshots")
            ticks = _published_ticks(robot)
            if last_tick is None:
                if ticks:
                    last_tick = max(ticks)
                    last_action_ids = _finished_action_ids(robot, arms)
            else:
                new_ticks = [value for value in ticks if value > last_tick]
                for index, tick in enumerate(new_ticks):
                    latest = index == len(new_ticks) - 1
                    # action.json keeps only the latest action per arm; only the newest snapshot can be matched to it.
                    actions = (
                        await _settled_actions(robot, arms, last_action_ids)
                        if latest else {arm: None for arm in arms}
                    )
                    if await _review_pair(
                        ctx, robot, record, body, self.params.camera, descriptions,
                        last_tick, tick, last_action_ids, actions,
                    ):
                        reviewed += 1
                    if latest:
                        last_action_ids.update({
                            arm: action["id"] for arm, action in actions.items()
                            if action is not None and action.get("status") not in ("pending", "running")
                        })
                    last_tick = tick
            peers = ctx.peers()
            if all(peer.state == "ended" for peer in peers):
                return Outcome("done", f"reviewed {reviewed} snapshot(s); every node connected to it has ended")
            await ctx.wait_for_message(_POLL_SECONDS)
            await ctx.take_messages()


def _published_ticks(robot: RobotClient) -> list[int]:
    folder = history_dir(robot.folder)
    if not folder.is_dir():
        return []
    ticks: list[int] = []
    for entry in folder.iterdir():
        if entry.is_dir() and entry.name.isdigit():
            tick = int(entry.name)
            if state_path(robot.folder, tick).is_file() and observation_path(robot.folder, tick).is_file():
                ticks.append(tick)
    return sorted(ticks)


def _finished_action_ids(robot: RobotClient, arms: tuple[str, ...]) -> dict[str, str]:
    ids: dict[str, str] = {}
    for arm in arms:
        action = robot.read_action(arm)
        if action is not None and action.get("status") not in ("pending", "running"):
            ids[arm] = str(action["id"])
    return ids


async def _settled_actions(
    robot: RobotClient, arms: tuple[str, ...], previous_ids: dict[str, str]
) -> dict[str, dict[str, Any] | None]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _SETTLE_SECONDS
    while True:
        actions = {arm: robot.read_action(arm) for arm in arms}
        # A finished snapshot is written just before the action's own status; give that write a moment.
        unfinished = [
            arm for arm, action in actions.items()
            if action is not None
            and action.get("status") in ("pending", "running")
            and action.get("id") != previous_ids.get(arm)
        ]
        if not unfinished or loop.time() >= deadline:
            return actions
        await asyncio.sleep(_SETTLE_POLL)


def _choose_camera(
    record: dict[str, Any], before_obs: dict[str, Any], after_obs: dict[str, Any], requested: str | None
) -> str | None:
    cameras = record.get("cameras") or {}
    observed = [
        name for name in cameras
        if name in before_obs["cameras"] and name in after_obs["cameras"]
        and Path(before_obs["cameras"][name]["image"]).is_file()
        and Path(after_obs["cameras"][name]["image"]).is_file()
    ]
    if requested is not None:
        return requested if requested in observed else None
    fixed = [name for name in observed if "on the wrist of" not in str(cameras.get(name, ""))]
    return fixed[0] if fixed else None


def _worth_report(review: ArmReview) -> bool:
    if review.action is not None:
        return True
    if review.moved_cm > _MOVE_REPORT_CM or review.rotated_deg > _TURN_REPORT_DEG:
        return True
    if review.gripper is not None and abs(review.gripper.after - review.gripper.before) > _GRIPPER_REPORT:
        return True
    return False


def _new_actions(
    actions: dict[str, dict[str, Any] | None], previous_ids: dict[str, str]
) -> dict[str, dict[str, Any]]:
    fresh: dict[str, dict[str, Any]] = {}
    for arm, action in actions.items():
        if action is None or action.get("id") == previous_ids.get(arm):
            continue
        if action.get("status") in ("pending", "running"):
            continue
        fresh[arm] = action
    return fresh


async def _review_pair(
    ctx: NodeContext,
    robot: RobotClient,
    record: dict[str, Any],
    body: str,
    requested_camera: str | None,
    descriptions: dict[str, str],
    before_tick: int,
    after_tick: int,
    previous_action_ids: dict[str, str],
    actions: dict[str, dict[str, Any] | None],
) -> bool:
    """Review one snapshot against the previous one, send the message if anything happened; whether one went out."""
    before_state = robot.read_state(before_tick)
    after_state = robot.read_state(after_tick)
    if before_state is None or after_state is None:
        return False
    before_obs = robot.read_observation(before_tick)
    after_obs = robot.read_observation(after_tick)
    if before_obs is None or after_obs is None:
        return False
    new_actions = _new_actions(actions, previous_action_ids)
    all_reviews: list[ArmReview] = []
    reported: list[ArmReview] = []
    for arm in sorted(set(before_state["arms"]) & set(after_state["arms"])):
        review = compare_arm(
            arm, before_state["arms"][arm], after_state["arms"][arm], new_actions.get(arm), descriptions.get(arm, "")
        )
        all_reviews.append(review)
        if _worth_report(review):
            reported.append(review)
    camera_name = _choose_camera(record, before_obs, after_obs, requested_camera)
    before_camera = after_camera = None
    visual: VisualChange | None = None
    if camera_name is not None:
        before_camera = before_obs["cameras"][camera_name]
        after_camera = after_obs["cameras"][camera_name]
        focus_before = [review.before_pose[:3] for review in all_reviews]
        focus_after = [review.after_pose[:3] for review in all_reviews]
        focus_after += [review.target_pose[:3] for review in all_reviews if review.target_pose is not None]
        visual = compare_frames(
            camera_name, record, before_state, after_state, before_camera, after_camera, focus_before, focus_after
        )
    if not reported and not (visual is not None and visual.changed_pixels):
        return False
    text = _summary_text(body, before_tick, after_tick, reported, visual)
    refs: list[Ref] = []
    if before_camera is not None and after_camera is not None:
        image = draw_review(
            after_camera["image"], before_camera, after_camera, reported, visual, before_tick, after_tick
        )
        ref = Ref(producer=ctx.node_id, producer_instance=ctx.instance_id, folder="reviews", key=str(after_tick))
        folder = ctx.ref_dir(ref)
        folder.mkdir(parents=True, exist_ok=True)
        image.save(folder / "review.png")
        refs.append(ref)
    sent = False
    for peer in ctx.peers():
        if peer.state == "ended":
            continue
        try:
            await ctx.send_message(peer.node, text=text, refs=refs)
            sent = True
        except NodeError:
            # The node ended or was disconnected while the review was being made; there is nobody left to tell.
            continue
    return sent


def _summary_text(
    body: str,
    before_tick: int,
    after_tick: int,
    arms: list[ArmReview],
    visual: VisualChange | None,
) -> str:
    head = f"Action review, body {body}, tick {before_tick} -> {after_tick}"
    clauses = [_arm_clause(review) for review in arms]
    first = f"{head}: " + "; ".join(clauses) + "." if clauses else f"{head}: no arm state change to report."
    if visual is None:
        second = "Object/scene change: not checked (no camera with both snapshots)."
    elif visual.changed_pixels == 0:
        second = f"Object/scene change on {visual.camera} (rough): no significant change near the gripper."
    else:
        largest = visual.regions[0]
        second = (
            f"Object/scene change on {visual.camera} (rough): {visual.changed_pixels} px changed "
            f"({visual.fraction * 100:.2f}%), largest patch {largest.area} px at "
            f"[{largest.left},{largest.top},{largest.right},{largest.bottom}]"
        )
        if (
            visual.median_depth_change_cm is not None
            and visual.median_abs_depth_change_cm is not None
            and visual.depth_p10_cm is not None
            and visual.depth_p90_cm is not None
        ):
            second += (
                f"; depth shift median {visual.median_depth_change_cm:+.2f} cm "
                f"(median |shift| {visual.median_abs_depth_change_cm:.2f} cm, "
                f"p10-p90 {visual.depth_p10_cm:.2f}-{visual.depth_p90_cm:.2f} cm)"
            )
        second += "."
    return first + "\n" + second


def _arm_clause(review: ArmReview) -> str:
    clause = f"{review.arm} moved {review.moved_cm:.2f} cm, turned {review.rotated_deg:.2f} deg"
    action = review.action
    if action is not None:
        kind = action.get("action_type", "?")
        status = action.get("status", "?")
        run = action.get("run")
        clause += f"; action {kind} ({status}" + (f", run {run}" if run else "") + ")"
        if review.target_position_error_cm is not None and review.target_rotation_error_deg is not None:
            clause += (
                f", target error {review.target_position_error_cm:.2f} cm / "
                f"{review.target_rotation_error_deg:.2f} deg"
            )
        if status == "failed" and action.get("result"):
            clause += f": {action['result']}"
    gripper = review.gripper
    if gripper is not None:
        clause += f"; gripper {gripper.before:.2f} -> {gripper.after:.2f}"
        if gripper.command is not None:
            clause += f" (command {gripper.command:.2f})"
        if gripper.closing:
            if gripper.holding is True:
                clause += f"; closed on something (empty-close reading {gripper.empty_reading:.2f})"
            elif gripper.holding is False:
                clause += f"; closed on nothing (empty-close reading {gripper.empty_reading:.2f})"
            elif gripper.empty_reading is None:
                clause += "; body description gives no closed-on-nothing reading to compare"
            else:
                clause += (
                    f"; partial close above the empty-close reading {gripper.empty_reading:.2f}, "
                    "not an empty-close test"
                )
    return clause
