"""Report each new execution to the connected robot_agent that sent it, without a request."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import numpy as np
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field
from robot import RobotClient, body_names

from emerge.exceptions import NodeError
from emerge.graph.messages import Ref
from emerge.graph.node import Node, NodeContext, Outcome

from .comparison import Snapshot, compare
from .visualization import render

logger = logging.getLogger(__name__)


class BeforeAfterNode(Node):
    name = "before_after"
    description = (
        "Connect to robot_agent nodes working on one body. Start alongside them, before they act. "
        "Watches the body's snapshots and sends each action's sender a before/after image with measured "
        "arm motion, gripper opening and visual changes near the grasp point. Use a fixed camera. "
        "No requests, model calls or robot actions. Ends when every connected node has ended."
    )
    outcomes = ("done",)
    reads = (("robot", "Published snapshots and their action records for the configured body"),)

    class Params(BaseModel):
        model_config = ConfigDict(extra="forbid")

        body: str = Field(min_length=1, description="Body whose actions to compare, e.g. left.")
        camera: str = Field(default="cam_head", min_length=1, description="Fixed camera on this body.")
        box: tuple[int, int, int, int] | None = Field(
            default=None, description="Optional fixed patch [left, top, right, bottom), in pixels. "
            "Otherwise use the projected grasp point at the start of the action.",
        )

    async def setup(self, ctx: NodeContext) -> None:
        assert isinstance(self.params, self.Params)
        bodies = body_names(ctx.session_dir)
        if self.params.body not in bodies:
            raise NodeError(f"unknown body {self.params.body!r}, choose one from {bodies}")
        self.robot = RobotClient(ctx.session_dir, self.params.body)
        cameras = self.robot.read_body()["cameras"]
        if self.params.camera not in cameras:
            raise NodeError(f"unknown camera {self.params.camera!r}, choose one from {list(cameras)}")
        state = self.robot.read_state()
        self.tick = -1 if state is None else state["tick"]

    async def run(self, ctx: NodeContext) -> Outcome:
        sent = 0
        while await ctx.wait_for_run_permission():
            if all(peer.state == "ended" for peer in ctx.peers()):
                return Outcome("done", f"sent {sent} comparisons")
            self.tick, records = await asyncio.to_thread(self.robot.snapshot_actions_since, self.tick)
            for record in records:
                for arm, action in record["actions"].items():
                    sender = action["node"]
                    if action["run"] != ctx.run_id or not any(
                        p.node == sender and p.type == "robot_agent" and p.state == "running" for p in ctx.peers()
                    ):
                        continue
                    if not await ctx.wait_for_run_permission():
                        return Outcome("done", "stopped")
                    before, after = record["before"], record["after"]
                    refs = []
                    try:
                        text, image = await asyncio.to_thread(self._compare, arm, action, before, after)
                        ref = Ref(producer=ctx.node_id, producer_instance=ctx.instance_id,
                                  folder="comparisons", key=f"{after}-{action['id']}")
                        folder = ctx.ref_dir(ref)
                        folder.mkdir(parents=True, exist_ok=True)
                        await asyncio.to_thread(image.save, folder / "comparison.png")
                        refs.append(ref)
                    except (OSError, KeyError, ValueError, np.linalg.LinAlgError) as error:
                        text = f"Ticks {before} to {after}: comparison unavailable ({error})."
                    if not await ctx.wait_for_run_permission():
                        return Outcome("done", "stopped")
                    try:
                        await ctx.send_message(
                            sender, text=f"{self.robot.body}/{arm} {action['action_type']}. {text}",
                            data={"before": before, "after": after, "action_id": action["id"], "arm": arm},
                            refs=refs,
                        )
                    except NodeError as error:
                        # The sender can end or disconnect while its image is being drawn.
                        logger.info("could not deliver comparison to %s: %s", sender, error)
                        continue
                    sent += 1
            if await ctx.wait_for_message(0.1):
                await ctx.take_messages()
        return Outcome("done", "stopped")

    def _compare(self, arm: str, action: dict[str, Any], start: int, end: int) -> tuple[str, Image.Image]:
        assert isinstance(self.params, self.Params)
        pair = []
        for tick in (start, end):
            state = self.robot.read_state(tick)
            observation = self.robot.read_observation(tick)
            if state is None or observation is None:
                raise ValueError(f"missing snapshot at tick {tick}")
            pair.append(Snapshot.read(state, observation, arm, self.params.camera))
        before, after = pair
        box = self.params.box
        region = "Configured patch."
        if box is None:
            # Extrinsics take camera coordinates to body coordinates. Project in the reverse direction.
            x, y, z, _ = np.linalg.solve(before.extrinsics, [*before.pose[:3], 1.0])
            h, w = before.rgb.shape[:2]
            u, v, _ = before.intrinsics @ [x, y, z]
            if z > 0 and 0 <= u / z < w and 0 <= v / z < h:
                cx, cy = int(u / z), int(v / z)
                radius = max(1, round(before.intrinsics[0, 0] * 0.05 / z))
                box = max(0, cx - radius), max(0, cy - radius), min(w, cx + radius), min(h, cy + radius)
                region = "Patch around the initial grasp point, possibly including the fingers."
            else:
                box = (0, 0, w, h)
                region = "Grasp point outside view. Whole-image change only."
        parameters = action["parameters"]
        target = parameters.get("pose") if action["action_type"] == "move_ee" else None
        change = compare(before, after, box, target_pose=target, target_gripper=parameters.get("gripper"))
        return f"{change.summary} {region}", render(change)
