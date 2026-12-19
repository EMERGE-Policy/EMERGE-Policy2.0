"""Watch completed executions and deliver a visual comparison to each acting peer."""

from __future__ import annotations

import asyncio
import logging

import cv2
from pydantic import BaseModel, ConfigDict, Field

from emerge.exceptions import NodeError
from emerge.graph.messages import Ref
from emerge.graph.node import Node, NodeContext, Outcome
from emerge.nodes.before_after.compare import compare
from robot import RobotClient, body_names

logger = logging.getLogger(__name__)


class BeforeAfterNode(Node):
    name = "before_after"
    description = (
        "Connect to a robot_agent on the same body and start alongside it. Watches completed actions and "
        "sends their issuer a timestamped before/after picture, measured hand motion, goal error, gripper "
        "readings and an estimate of nearby object motion. Needs no requests or model. Ends with done "
        "when its peers have ended."
    )
    outcomes = ("done",)
    reads = (("robot", "One body's completed actions, state and camera snapshots"),)

    class Params(BaseModel):
        model_config = ConfigDict(extra="forbid")
        body: str = Field(min_length=1, description="Body name from list_bodies, as on the acting node.")
        empty: float = Field(default=0.20, ge=0, le=1, description="Empty full-close reading limit (X5 default).")

    async def run(self, ctx: NodeContext) -> Outcome | None:
        assert isinstance(self.params, self.Params)
        if self.params.body not in body_names(ctx.session_dir):
            raise NodeError(f"Unknown body {self.params.body!r}")
        client = RobotClient(ctx.session_dir, self.params.body)
        cursor = -1
        while await ctx.wait_for_run_permission():
            await ctx.take_messages()
            peers = {peer.node for peer in ctx.peers() if peer.state != "ended"}
            if not peers:
                return Outcome("done", "No connected node is still working.")
            cursor, records = await asyncio.to_thread(client.executions_since, cursor)
            for record in records:
                for arm, action in record["actions"].items():
                    node = action.get("node")
                    if action["run"] != ctx.run_id or node not in peers:
                        continue
                    if not await ctx.wait_for_run_permission():
                        return None
                    ref = Ref(producer=ctx.node_id, producer_instance=ctx.instance_id,
                              folder="comparisons", key=action["id"])
                    output = ctx.ref_dir(ref) / "comparison.png"
                    try:
                        text = await asyncio.to_thread(compare, client, record, arm, output, self.params.empty)
                    except (OSError, ValueError, KeyError, cv2.error):
                        logger.exception("Comparison failed for %s", action["id"])
                        text = f"[{record['before_tick']} -> {record['tick']}] {arm} comparison unavailable."
                    if not await ctx.wait_for_run_permission():
                        return None
                    try:
                        await ctx.send_message(node, text=text, refs=[ref] if output.is_file() else [])
                    except NodeError:
                        logger.info("Could not deliver %s to %s", action["id"], node, exc_info=True)
            await ctx.wait_for_message(timeout=0.15)
        return None
