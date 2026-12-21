"""The `action_comparison` node type: an asynchronous before/after review of one body's completed actions.

It is a read-only function node beside a `robot_agent`. It needs no request from the operator. It tails the body's
history.jsonl from its start, keeps records of the current run whose sender is a connected node, groups the
records that share a requester and a before/after snapshot pair, and sends each requester one message for each
group: measured arm motion and target residuals, a gripper close hint, a coarse fixed-camera scene difference,
and an annotated before/after image. The message's `data` carries the same numbers in a structured form.

The history records name the node and the pair of ticks, so a poll cannot mistake the next action for the one
that produced a snapshot. The records of one completed execution also carry `execution_id` and `execution_size`;
the node waits for the whole batch before comparing, so two arms ended by the same execution cannot be split
across two results by a poll. A replaced or interrupted action has no snapshot pair and is skipped. An instance
reads the current run from the beginning of the history, so a replacement can report earlier actions of that run
again. The node never holds an arm or moves the robot and ends with `done` when every connected node has ended.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from emerge.exceptions import NodeError, StopRequested
from emerge.graph.messages import Ref
from emerge.graph.node import Node, NodeContext, Outcome
from emerge.nodes.action_comparison.compare import (
    ComparisonSettings,
    compare_snapshots,
    comparison_data,
    describe,
)
from emerge.nodes.action_comparison.draw import draw_comparison
from robot import RobotClient, RobotError

# How often the history file is looked at while no connected node has ended, in seconds.
_POLL_SECONDS = 0.05


class ActionComparisonNode(Node):
    name = "action_comparison"
    description = (
        "Asynchronously compares the snapshots before and after each completed action of the connected node on "
        "one body, and sends that node a short text, JSON measurements and an annotated before/after image. It "
        "reports exact state changes: how far each arm moved and turned, its error to the move_ee pose target "
        "(also for the ego_* moves and turns), move_joints/go_home joint residual, and gripper opening before "
        "and after; a close command whose reading stays above the empty-close threshold is flagged as probably "
        "holding or touching something, while a reading at or below it is flagged empty. A fixed camera's RGB "
        "and depth difference gives a coarse scene/object change box and an approximate displacement; that is "
        "pixel evidence, not object recognition, and can include the gripper or its shadow. It takes no requests "
        "(text sent to it is ignored), holds no arm, moves nothing and does not decide whether the action "
        "succeeded. Put it beside a "
        "robot_agent, connect the two, and give both the same body; the result arrives between the operator's "
        "tool calls without the operator waiting. Every completed action by a connected node in the current run "
        "is reported once."
    )
    acts_on_environment = False
    # done: every node connected to it has ended.
    outcomes = ("done",)

    class Params(BaseModel):
        model_config = ConfigDict(extra="forbid")

        body: str = Field(min_length=1, description="The body whose actions and snapshots this node watches.")
        position_tolerance_cm: float = Field(
            default=0.5,
            gt=0,
            description="A pose target counts as reached when its position error is at most this, in centimetres.",
        )
        angle_tolerance_deg: float = Field(
            default=1.0,
            gt=0,
            description="A pose or joint target counts as reached when its angular error is at most this, in degrees.",
        )
        empty_gripper_max: float = Field(
            default=0.25,
            ge=0,
            le=1,
            description="After a completed action closed the gripper and its measured opening dropped, an opening "
            "at or below this is reported as closed on nothing (empty). The default is for the RoboDojo X5, which "
            "reads about 0.19 when closed on nothing.",
        )

    async def run(self, ctx: NodeContext) -> Outcome:
        assert isinstance(self.params, ActionComparisonNode.Params)
        settings = ComparisonSettings(
            position_tolerance_cm=self.params.position_tolerance_cm,
            angle_tolerance_deg=self.params.angle_tolerance_deg,
            empty_gripper_max=self.params.empty_gripper_max,
        )
        robot = RobotClient(ctx.session_dir, self.params.body)
        body_record = robot.read_body()
        offset = 0
        compared = 0
        pending: list[Mapping[str, Any]] = []
        while True:
            if not await ctx.wait_for_run_permission():
                raise StopRequested("stop requested while watching for completed actions")
            # This node has no request protocol: drain unsolicited text so a peer cannot grow its inbox forever.
            await ctx.take_messages()
            peers = {peer.node: peer for peer in ctx.peers()}
            active = {node for node, peer in peers.items() if peer.state != "ended"}
            if not active:
                return Outcome(
                    "done", f"compared {compared} action completion(s); every node connected to it has ended"
                )
            records, offset = robot.read_history(offset)
            pending.extend(records)
            ready, pending = _ready_groups(pending, ctx.run_id, active)
            if not records:
                await asyncio.sleep(_POLL_SECONDS)
                continue
            for group in ready:
                if peers[group[0]["node"]].state == "ended":
                    continue
                if await _publish(ctx, robot, body_record, group, settings):
                    compared += 1


def _ready_groups(
    records: Sequence[Mapping[str, Any]], run: str, active: set[str]
) -> tuple[list[list[Mapping[str, Any]]], list[Mapping[str, Any]]]:
    """Ready comparisons and records still waiting for the rest of their execution batch.

    A record with `execution_id` and `execution_size` belongs to an execution whose lines the writer appends
    one at a time. It is held until all `execution_size` records of that id are present. Legacy records without
    those fields are grouped immediately by requester and before/after tick pair.
    """
    batches: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    ready_records: list[Mapping[str, Any]] = []
    for record in records:
        if record.get("run") != run:
            continue
        execution_id, size = record.get("execution_id"), record.get("execution_size")
        if isinstance(execution_id, str) and execution_id and isinstance(size, int) and not isinstance(size, bool) and size > 0:
            batches[execution_id].append(record)
        else:
            ready_records.append(record)
    waiting: list[Mapping[str, Any]] = []
    for batch in batches.values():
        size = batch[0]["execution_size"]
        if len(batch) < size:
            waiting.extend(batch)
        else:
            ready_records.extend(batch)
    grouped: dict[tuple[str, int, int], list[Mapping[str, Any]]] = defaultdict(list)
    for record in ready_records:
        node = record.get("node")
        if node not in active:
            continue
        before, after = record.get("before_tick"), record.get("after_tick")
        if (
            not isinstance(before, int)
            or isinstance(before, bool)
            or not isinstance(after, int)
            or isinstance(after, bool)
            or after <= before
            or not isinstance(record.get("arm"), str)
        ):
            continue
        grouped[(str(node), before, after)].append(record)
    return list(grouped.values()), waiting


async def _publish(
    ctx: NodeContext,
    robot: RobotClient,
    body_record: Mapping[str, Any],
    records: Sequence[Mapping[str, Any]],
    settings: ComparisonSettings,
) -> bool:
    """Compare one group, save its image under a ref, and send it; False when the requester has ended."""
    requester = str(records[0]["node"])
    before_tick, after_tick = int(records[0]["before_tick"]), int(records[0]["after_tick"])
    before_state, after_state = robot.read_state(before_tick), robot.read_state(after_tick)
    before_observation, after_observation = robot.read_observation(before_tick), robot.read_observation(after_tick)
    if before_state is None or after_state is None or before_observation is None or after_observation is None:
        raise RobotError(
            f"body {robot.body!r} has no complete snapshots at ticks {before_tick} and {after_tick}"
        )
    comparison = compare_snapshots(
        robot.body,
        records,
        before_state,
        after_state,
        before_observation,
        after_observation,
        body_record,
        settings,
    )
    text = describe(comparison, settings)
    image = draw_comparison(comparison, before_observation, after_observation, text)
    key = comparison.arms[0].action_id or f"{before_tick}-{after_tick}"
    ref = Ref(producer=ctx.node_id, producer_instance=ctx.instance_id, folder="comparisons", key=key)
    folder = ctx.ref_dir(ref)
    folder.mkdir(parents=True, exist_ok=True)
    image.save(folder / "comparison.png")
    try:
        await ctx.send_message(
            requester, text=text, data=comparison_data(comparison), refs=[ref]
        )
    except NodeError:
        # The requester ended or was disconnected after it sent the action: there is no one left to tell.
        return False
    return True
