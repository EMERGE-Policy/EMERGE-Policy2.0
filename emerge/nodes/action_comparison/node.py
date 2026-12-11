"""Deliver action comparisons to the connected nodes that sent the actions.

The simulation records the exact snapshot ticks. This node follows those completions independently of
the operator's tool calls, reads immutable snapshots and sends a text summary with an annotated image.
"""

from __future__ import annotations

import asyncio

from pydantic import BaseModel, ConfigDict, Field

from robot import RobotClient, RobotError

from emerge.exceptions import NodeError
from emerge.graph.messages import Ref
from emerge.graph.node import Node, NodeContext, Outcome
from emerge.nodes.action_comparison.evidence import compare

# The interval between reads of the append-only action history, in seconds.
_POLL_INTERVAL = 0.1


class ActionComparisonNode(Node):
    name = "action_comparison"
    description = (
        "Automatically compares snapshots before and after actions sent by connected operating nodes on one "
        "body. Configure the body and a fixed RGB-D camera and connect the operating nodes; they send no requests. "
        "The sender receives the two ticks, gripper motion, visual change and a closing hint with an annotated "
        "image. The hint needs an empty-gripper calibration and is not proof of a grasp. Ends when its peers end."
    )
    reads = (("action_history", "Completed actions and their two snapshots in the configured body's folder."),)
    outcomes = ("done",)

    class Params(BaseModel):
        model_config = ConfigDict(extra="forbid")

        body: str = Field(
            pattern=r"^[^/\\:]+$",
            description="The body whose history to follow, as listed by list_bodies.",
        )
        camera: str = Field(min_length=1, description="A fixed RGB-D camera of the body, as listed by list_bodies.")
        empty_gripper: float | None = Field(
            default=None, ge=0, le=1,
            description="Measured reading when this gripper is fully closed on nothing; omit to disable the hint.",
        )
        gripper_tolerance: float = Field(
            default=0.03, gt=0, le=1,
            description="Reading margin around empty_gripper for the fully closed gripper, on its normalized scale.",
        )

    async def setup(self, ctx: NodeContext) -> None:
        assert isinstance(self.params, self.Params)
        if self.params.body in {".", ".."}:
            raise NodeError(f"invalid body {self.params.body!r}")
        try:
            self.robot = RobotClient(ctx.session_dir, self.params.body)
            cameras = self.robot.read_body()["cameras"]
        except RobotError as e:
            raise NodeError(str(e)) from e
        if self.params.camera not in cameras:
            raise NodeError(f"body {self.params.body!r} has no camera {self.params.camera!r}; choose one of {list(cameras)}")

    async def run(self, ctx: NodeContext) -> Outcome:
        assert isinstance(self.params, self.Params)
        offset = sent = 0
        while await ctx.wait_for_run_permission():
            await ctx.take_messages()
            active = {peer.node for peer in ctx.peers() if peer.state != "ended"}
            if not active:
                break
            offset, completions = self.robot.read_action_completions(offset)
            for completion in completions:
                action = completion.action
                if action.run != ctx.run_id or action.node is None or action.node not in active:
                    continue
                if not await ctx.wait_for_run_permission():
                    return Outcome("done", f"sent {sent} action comparison(s)")
                text, image, data = await asyncio.to_thread(
                    compare, self.robot, completion, self.params.camera,
                    self.params.empty_gripper, self.params.gripper_tolerance,
                )
                refs = []
                if image is not None:
                    ref = Ref(
                        producer=ctx.node_id, producer_instance=ctx.instance_id,
                        folder="comparisons", key=action.id,
                    )
                    folder = ctx.ref_dir(ref)
                    folder.mkdir(parents=True, exist_ok=True)
                    path = folder / "comparison.png"
                    if not path.is_file():
                        await asyncio.to_thread(image.save, path)
                    refs.append(ref)
                try:
                    await ctx.send_message(action.node, text=text, data=data, refs=refs)
                except NodeError:
                    # The sender may end or disconnect while the comparison is running.
                    if any(peer.node == action.node and peer.state != "ended" for peer in ctx.peers()):
                        raise
                    continue
                sent += 1
            await asyncio.sleep(_POLL_INTERVAL)
        return Outcome("done", f"sent {sent} action comparison(s)")
