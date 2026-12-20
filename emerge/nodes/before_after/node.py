"""The `before_after` node type: asynchronous before-after action comparison for connected operating nodes.

It watches one body's snapshot folder (`robot/<body>/`) without requiring notifications from the operating node.
Whenever a new tick is published, it compares the new snapshot against the previous tick:

    1. exact end-effector translation (cm), rotation (deg), and target pose / ego-command error;
    2. gripper opening change and whether a closing motion stopped above the empty-close baseline;
    3. RGB and depth differences on a fixed camera to surface scene/object motion outside the end effector.

It sends the annotated side-by-side comparison image (under ref folder `comparisons`, key `<before>_<after>`),
structured metrics, and a concise objective summary to the connected peer acting on the body (or all active
connected peers when no holder matches). It never decides whether the task succeeded; the operating node makes
that judgment. It ends with `done` once every node connected to it has ended.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from robot import RobotClient, RobotError
from robot.base.protocol.actions import ActionFile

from emerge.exceptions import NodeError
from emerge.graph.messages import Ref
from emerge.graph.node import Node, NodeContext, Outcome
from emerge.nodes.before_after.compare import compare_ticks

# Default interval between snapshot polls, in seconds.
DEFAULT_POLL_INTERVAL = 0.2


class BeforeAfterNode(Node):
    name = "before_after"
    description = (
        "Watches one body's robot snapshots asynchronously and compares every new tick with the previous one: "
        "exact end-effector displacement and command-target error, gripper opening reading after closing, and "
        "fixed-camera RGB/depth scene changes. Sends an annotated side-by-side comparison image and objective "
        "metrics to the connected robot_agent node after each action without blocking it. Place one beside a "
        "robot_agent node working on a body and connect the two. It moves nothing, calls no model of its own, "
        "and ends with done once every node connected to it has ended."
    )
    acts_on_environment = False
    # done: every node connected to it has ended after watching and comparing snapshots while they ran.
    outcomes = ("done",)
    reads = (
        (
            "robot_snapshots",
            "Watches a body's state, observation and action files to compare consecutive ticks after each action",
        ),
    )

    class Params(BaseModel):
        model_config = ConfigDict(extra="forbid")

        body: str = Field(
            min_length=1,
            description="The body whose snapshots to watch and compare, as list_bodies names it.",
        )
        camera: str | None = Field(
            default=None,
            description="Optional camera of the body to render and diff; defaults to the first fixed (non-wrist) camera.",
        )
        poll_interval: float = Field(
            default=DEFAULT_POLL_INTERVAL,
            gt=0,
            le=10.0,
            description="Seconds between snapshot checks when no peer event wakes the node.",
        )

    async def run(self, ctx: NodeContext) -> Outcome:
        assert isinstance(self.params, BeforeAfterNode.Params)
        try:
            robot = RobotClient(ctx.session_dir, self.params.body)
        except RobotError as e:
            raise NodeError(f"before_after: {e}") from None

        body_record = robot.read_body()
        camera, is_wrist = _select_camera(body_record["cameras"], self.params.camera, self.params.body)

        last_tick: int | None = None
        compared = 0
        seen_peers = False

        while await ctx.wait_for_run_permission():
            peers = ctx.peers()
            if peers:
                seen_peers = True
            active_peers = [peer.node for peer in peers if peer.state != "ended"]

            state = robot.read_state()
            if state is not None:
                tick = int(state["tick"])
                if last_tick is None:
                    last_tick = tick
                elif tick > last_tick:
                    before_state = robot.read_state(last_tick)
                    after_state = robot.read_state(tick)
                    if before_state is not None and after_state is not None:
                        before_obs = robot.read_observation(last_tick)
                        after_obs = robot.read_observation(tick)
                        action_file = ActionFile.read(robot.folder)
                        comparison = compare_ticks(
                            self.params.body,
                            before_state,
                            after_state,
                            before_obs,
                            after_obs,
                            action_file,
                            camera,
                            is_wrist_camera=is_wrist,
                        )
                        recipients = _select_recipients(active_peers, action_file, ctx.run_id)
                        if recipients:
                            refs = []
                            if comparison.image is not None:
                                ref = Ref(
                                    producer=ctx.node_id,
                                    producer_instance=ctx.instance_id,
                                    folder="comparisons",
                                    key=f"{last_tick}_{tick}",
                                )
                                folder = ctx.ref_dir(ref)
                                folder.mkdir(parents=True, exist_ok=True)
                                comparison.image.save(folder / "comparison.png")
                                refs.append(ref)
                            for recipient in recipients:
                                try:
                                    await ctx.send_message(
                                        recipient,
                                        text=comparison.text,
                                        data=comparison.data,
                                        refs=refs,
                                    )
                                except NodeError:
                                    # The peer ended or was disconnected meanwhile.
                                    continue
                            compared += 1
                    last_tick = tick

            if seen_peers and not active_peers:
                break
            await ctx.wait_for_message(self.params.poll_interval)

        return Outcome("done", f"compared {compared} transition(s); every node connected to it has ended")


def _select_camera(cameras: dict[str, str], requested: str | None, body: str) -> tuple[str | None, bool]:
    """Choose the camera to diff and whether it is mounted on a wrist."""
    if not cameras:
        return None, False
    if requested is not None:
        if requested not in cameras:
            raise NodeError(f"before_after: body {body!r} has no camera {requested!r}; its cameras are {list(cameras)}")
        return requested, "on the wrist of " in cameras[requested]
    for name, description in cameras.items():
        if "on the wrist of " not in description:
            return name, False
    first = next(iter(cameras))
    return first, "on the wrist of " in cameras[first]


def _select_recipients(active_peers: list[str], action_file: ActionFile, run_id: str) -> list[str]:
    """Active connected peers that hold an arm of this body in `run_id`, or all active peers if none match."""
    if not active_peers:
        return []
    holders = {
        arm.holder.node
        for arm in action_file.arms.values()
        if arm.holder is not None and arm.holder.run == run_id
    }
    matched = [node for node in active_peers if node in holders]
    return matched if matched else active_peers
