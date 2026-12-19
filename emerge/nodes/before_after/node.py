"""Watch the snapshots of one body without holding an arm or asking a peer to announce its actions.

The first state is the baseline. Each later state is paired with it and becomes the next baseline. Peers
choose their own camera and body-frame focus (metres); peers with the same settings share one immutable ref.
Explicit image pairs use their request's sequence number and never change the baseline.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from emerge.exceptions import NodeError, StopRequested
from emerge.graph.messages import Ref
from emerge.graph.node import Node, Outcome
from emerge.nodes.before_after.compare import compare_ticks
from robot import RobotClient, RobotError
from robot.base.protocol.actions import ActionFile
from robot.base.protocol.paths import (
    body_dir,
    body_path,
    history_dir,
    robot_dir,
    snapshot_tick,
)

if TYPE_CHECKING:
    from emerge.graph.messages import NodeMessage
    from emerge.graph.node import NodeContext

# State polling interval and the grace period for action.json to catch up with a published snapshot, in seconds.
_POLL = 0.1
_ACTION_SETTLE = 0.5
_Focus = tuple[str | None, tuple[float, ...] | None]


class BeforeAfterNode(Node):
    name = "before_after"
    description = (
        "Watches one body's snapshots and compares consecutive ticks after each action: how far the gripper moved, "
        "how close it came to its target, what its grasp reading suggests, and what changed in the scene. Sends "
        "the measurements and an annotated image asynchronously to connected robot_agent nodes, without being "
        "asked. A peer may set a focus point or camera, or ask about two specific images. It moves nothing and "
        "ends with done once every node connected to it has ended."
    )
    acts_on_environment = False
    outcomes = ("done",)
    reads = (("robot", "body snapshots (state.json, observation.json, obs/<tick>/) and action.json"),)

    class Params(BaseModel):
        model_config = ConfigDict(extra="forbid")

        body: str = Field(min_length=1, description="The body whose snapshots to watch.")
        camera: str | None = Field(default=None, description="The camera to compare; otherwise prefer a fixed view.")

    class Request(BaseModel):
        """Comparisons arrive after every action without a request. Set a 3D focus point or override the camera
        for your comparisons, or give two snapshot images to receive a comparison of those images now."""

        model_config = ConfigDict(extra="forbid")

        before_image: str | None = Field(default=None, description="The earlier image, as read_observation gives it.")
        after_image: str | None = Field(default=None, description="The later snapshot image of the same camera.")
        camera: str | None = Field(default=None, description="The camera to use for your automatic comparisons.")
        target_point: Annotated[list[float], Field(min_length=3, max_length=3)] | None = Field(
            default=None, description="Focus near this [x, y, z] point in the body's frame, in metres."
        )

        @model_validator(mode="after")
        def paired_images(self) -> BeforeAfterNode.Request:
            if (self.before_image is None) != (self.after_image is None):
                raise ValueError("give before_image and after_image together")
            return self

    async def run(self, ctx: NodeContext) -> Outcome:
        assert isinstance(self.params, BeforeAfterNode.Params)
        folder = body_dir(robot_dir(ctx.session_dir), self.params.body)
        default = (self.params.camera, None)
        settings: dict[str, _Focus] = {}
        sent_count = 0
        robot = None
        last_state = None
        completed: dict[str, str] = {}
        history: dict[_Focus, dict[str, str]] = {}
        while await ctx.wait_for_run_permission():
            if robot is None and body_path(folder).is_file():
                robot = RobotClient(ctx.session_dir, self.params.body)
                last_state = robot.read_state()
                completed = {name: arm.action.id for name, arm in ActionFile.read(folder).arms.items()
                             if arm.action is not None and not arm.action.unfinished}
            messages = await ctx.take_messages()
            if not messages and all(peer.state == "ended" for peer in ctx.peers()):
                return Outcome("done", f"sent {sent_count} comparison(s); every node connected to it has ended")
            for message in messages:
                request = self.Request.model_validate(message.data)
                camera, point = settings.get(message.sender, default)
                focus = (request.camera if request.camera is not None else camera,
                         tuple(request.target_point) if request.target_point is not None else point)
                settings[message.sender] = focus
                if request.before_image is not None and robot is not None:
                    sent_count += await _requested(ctx, robot, message, request, focus)
                else:
                    text = (f"Comparison settings: camera {focus[0] or 'automatic'}, focus {focus[1]}."
                            if request.before_image is None else f"No snapshot yet for body {self.params.body!r}.")
                    with suppress(NodeError):
                        await ctx.send_message(message.sender, text=text)
            state = robot.read_state() if robot is not None else None
            if state is not None and last_state is not None and state["tick"] > last_state["tick"]:
                loop = asyncio.get_running_loop()
                deadline = loop.time() + _ACTION_SETTLE
                action_file = ActionFile.read(folder)
                while any(a.run == ctx.run_id for a in action_file.unfinished().values()) and loop.time() < deadline:
                    await asyncio.sleep(min(_POLL, deadline - loop.time()))
                    if not await ctx.wait_for_run_permission():
                        raise StopRequested("stop requested")
                    action_file = ActionFile.read(folder)
                # A single action may take many simulation ticks. Only *published* intervening
                # snapshots or a newer state invalidate the association with the latest action.
                latest = robot.read_state()
                first, last = last_state["tick"], state["tick"]
                paired = latest is not None and latest["tick"] == last and (
                    last == first + 1 or not any(path.name.isdigit() and first < int(path.name) < last
                                                 for path in history_dir(folder).iterdir())
                )
                if not paired:
                    history.clear()
                actions = {}
                holders = set()
                for name, arm in action_file.arms.items():
                    action = arm.action
                    if (action and action.run == ctx.run_id and not action.unfinished
                            and completed.get(name) != action.id):
                        if paired:
                            actions[name] = action.to_json()
                        if latest is not None and latest["tick"] == last:
                            completed[name] = action.id
                    if arm.holder and arm.holder.run == ctx.run_id and (
                        name in actions or last_state["arms"].get(name) != state["arms"].get(name)
                    ):
                        holders.add(arm.holder.node)
                active = [p.node for p in ctx.peers() if p.state != "ended"]
                groups: dict[_Focus, list[str]] = defaultdict(list)
                for peer in [p for p in active if p in holders] or active:
                    groups[settings.get(peer, default)].append(peer)
                history = {focus: history.get(focus, {}) for focus in groups}
                for focus, peers in groups.items():
                    key = f"{last_state['tick']}_{state['tick']}"
                    if len(groups) > 1:
                        key += f"_{peers[0]}"
                    sent_count += await _deliver(
                        ctx, robot, last_state["tick"], state["tick"], focus, actions, peers, key,
                        history[focus], paired,
                    )
            if state is not None:
                last_state = state
            if not all(peer.state == "ended" for peer in ctx.peers()):
                await ctx.wait_for_message(_POLL)
        raise StopRequested("stop requested")


async def _requested(
    ctx: NodeContext, robot: RobotClient, message: NodeMessage, request: BeforeAfterNode.Request, focus: _Focus,
) -> int:
    assert request.before_image is not None and request.after_image is not None
    try:
        paths = (request.before_image, request.after_image)
        before, after = (robot.read_camera(ctx.session_dir / path) for path in paths)
        if before["camera"] != after["camera"] or (request.camera is not None and request.camera != after["camera"]):
            raise RobotError("give two images from the same camera and name that camera if overriding it")
        ticks = [snapshot_tick(robot.folder, Path(entry["image"])) for entry in (before, after)]
    except RobotError as e:
        with suppress(NodeError):
            await ctx.send_message(message.sender, text=f"Comparison could not be made: {e}")
        return 0
    assert ticks[0] is not None and ticks[1] is not None
    return await _deliver(ctx, robot, ticks[0], ticks[1], (after["camera"], focus[1]), None,
                          [message.sender], f"req_{message.seq}")


async def _deliver(
    ctx: NodeContext, robot: RobotClient, before: int, after: int, focus: _Focus,
    actions: Mapping[str, Mapping[str, Any]] | None, peers: Sequence[str], key: str,
    history: dict[str, str] | None = None, paired: bool | None = None,
) -> int:
    """Publish one immutable image for this group. A disconnected peer does not prevent the others receiving it."""
    refs = []
    data = None
    try:
        comparison = await asyncio.to_thread(compare_ticks, robot, before, after, camera=focus[0],
                                             target_point=focus[1], actions=actions, previous=history,
                                             paired=paired)
        if history is not None:
            history.clear()
            if paired:
                history.update({a.arm: a.grasp_indication for a in comparison.arms})
        ref = Ref(producer=ctx.node_id, producer_instance=ctx.instance_id, folder="comparisons", key=key)
        folder = ctx.ref_dir(ref)
        folder.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(comparison.image.save, folder / "comparison.png")
        refs.append(ref)
        text, data = comparison.text, comparison.data
    except RobotError as e:
        if history is not None:
            history.clear()
        text = f"Comparison could not be made: {e}"
    delivered = False
    for peer in peers:
        with suppress(NodeError):
            await ctx.send_message(peer, text=text, data=data, refs=refs)
            delivered = True
    return int(delivered and bool(refs))
