"""Review published executions for connected operators without asking them to wait.

The simulation appends the sender and snapshot ticks to the body's history. Read each complete line once
per reviewer instance, including actions this run finished while the reviewer was starting. Never infer
the sender from the current holder or pair an action with the latest image: both can have changed.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field

from robot import RobotClient, body_names
from robot.base.protocol.paths import history_path

from emerge.exceptions import NodeError
from emerge.graph.messages import Ref
from emerge.graph.node import Node, NodeContext, Outcome
from emerge.nodes.action_review.motion import compare_motion
from emerge.nodes.action_review.vision import compare_views

if TYPE_CHECKING:
    from pathlib import Path

logger = logging.getLogger(__name__)

# Seconds between checks while the operating nodes are working.
_POLL = 0.1


class ActionReviewNode(Node):
    """A read-only observer of one body's completed executions."""

    name = "action_review"
    description = (
        "Connect to robot_agent nodes on the same body. After each action with a published snapshot, automatically "
        "send its issuer the before and after ticks, end-effector motion, command errors where available, measured "
        "opening, and a labelled image pair when possible. Nearby foreground motion and contact are clues only. "
        "Takes no requests, moves nothing, and ends when its connected operators have ended."
    )
    acts_on_environment = False
    outcomes = ("done",)
    reads = (("history", "The body's action endings"), ("obs", "The corresponding states and camera images"))

    class Params(BaseModel):
        model_config = ConfigDict(extra="forbid")

        body: str = Field(min_length=1, description="The connected operators' body, as named by list_bodies.")

    async def run(self, ctx: NodeContext) -> Outcome:
        assert isinstance(self.params, self.Params)
        body = self.params.body
        if body not in body_names(ctx.session_dir):
            raise NodeError(f"no body {body!r} to review")
        robot = RobotClient(ctx.session_dir, body)
        path = history_path(robot.folder)
        offset = sent = 0
        while await ctx.wait_for_run_permission():
            peers = {p.node for p in ctx.peers() if p.type == "robot_agent" and p.state != "ended"}
            if not peers:
                break
            offset, records = _read_endings(path, offset, ctx.run_id, peers)
            for record in records:
                if not await ctx.wait_for_run_permission():
                    break
                text, data, refs = await asyncio.to_thread(_review, robot, record, ctx)
                try:
                    await ctx.send_message(record["node"], text=text, data=data, refs=refs)
                except NodeError as error:
                    # The operator may have ended or been disconnected while the comparison was drawn.
                    logger.debug("could not deliver review of %s: %s", record["id"], error)
                    continue
                sent += 1
            # No requests are needed. Drain unsolicited notes so the wait cannot spin on a queued message.
            await ctx.take_messages()
            await ctx.wait_for_message(_POLL)
        return Outcome("done", f"sent {sent} action review(s) for {body}")


def _read_endings(path: Path, offset: int, run: str, peers: set[str]) -> tuple[int, list[dict[str, Any]]]:
    """Advance only past newline-terminated records. The last write may still be in progress."""
    if not path.exists():
        return offset, []
    records = []
    with path.open("rb") as stream:
        stream.seek(offset)
        for line in stream:
            if not line.endswith(b"\n"):
                break
            offset += len(line)
            try:
                record = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                logger.warning("skipping invalid history line ending at byte %d", offset)
                continue
            if not isinstance(record, dict) or record.get("run") != run or record.get("node") not in peers:
                continue
            start, end = record.get("before_tick"), record.get("after_tick")
            if isinstance(start, int) and isinstance(end, int) and 0 <= start < end:
                records.append(record)
    return offset, records


def _review(
    robot: RobotClient, record: dict[str, Any], ctx: NodeContext
) -> tuple[str, dict[str, Any], list[Ref]]:
    """Measurements in the body's frame and an optional image in the action's own ref directory."""
    arm, start, end = record["arm"], record["before_tick"], record["after_tick"]
    heading = f"{robot.body}/{arm} {record['action_type']} ({record['status']}), ticks {start} -> {end}"
    data = dict(action_id=record["id"], body=robot.body, arm=arm, before_tick=start, after_tick=end)
    before, after = robot.read_state(start), robot.read_state(end)
    if before is None or after is None:
        return f"{heading}: missing snapshot state, no comparison.", data, []
    motion = compare_motion(before["arms"][arm], after["arms"][arm], record, robot.read_body()["arms"][arm])
    note, image = compare_views(robot, arm, before, after, motion.caption())
    data.update(motion=asdict(motion), vision=note)
    refs = []
    if image is not None:
        ref = Ref(producer=ctx.node_id, producer_instance=ctx.instance_id, folder="reviews", key=record["id"])
        folder = ctx.ref_dir(ref)
        folder.mkdir(parents=True, exist_ok=True)
        image.save(folder / "comparison.png")
        refs.append(ref)
    return f"{heading}: {motion.summary()}. {note}", data, refs
