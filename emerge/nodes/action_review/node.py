"""The `action_review` node type: what each action of the nodes connected to it did, from the snapshots before and
after it, sent to the node that acted.

It works for the operating nodes (`robot_agent`) the main agent connects to it, and needs nothing from them: no
request, no word that an action was sent. It watches every body's actions (`RobotClient.read_action`), and once an
action that ran ends, sent by a node connected to it (the action names its sender, `node`), compares the body's
snapshot that action ended with to the one before it (review.py) and sends the sender the review: its text, and
in a ref under `reviews` the image, written once and never changed. Its sender does not wait for it: the review
comes into its conversation whenever it is done, usually within a second of the action's end.

Which snapshots: the simulation publishes a snapshot when an execution ends, before it writes the endings of its
actions, and starts the next execution from it. So the snapshot an action ended with is the latest one when its
ending shows, and the one it started from is the snapshot kept before that one. While the node that sent it holds
the arm, as an operating node does, the simulation waits for that node's next action and nothing else can move
in between; an arm nobody holds lets the world go on, and a review of it may compare later snapshots.

Actions of one execution, one body and one sender are reviewed together; an action that ended without running
(failed before it started, replaced, its run ended) is not reviewed, nor one that had ended before this node
started. It ends with `done` once every node connected to it has ended; a message sent to it is left unread.
"""

from __future__ import annotations

import logging
from typing import Any

from robot import RobotClient, body_names
from robot.base.protocol.actions import UNFINISHED
from robot.base.protocol.paths import history_dir

from emerge.exceptions import NodeError, StopRequested
from emerge.graph.messages import Ref
from emerge.graph.node import Node, NodeContext, Outcome
from emerge.nodes.action_review.review import review

logger = logging.getLogger(__name__)

# How often the bodies' actions are looked at, in seconds.
POLL = 0.1


class ActionReviewNode(Node):
    name = "action_review"
    description = (
        "Reviews every action the robot_agent nodes connected to it send, as soon as it has ended, and sends the "
        "node that sent it what it did: how far the end effector moved and turned, in its own directions, and how "
        "far it stopped from a pose it was sent to; the gripper's reading before and after, and whether the "
        "fingers met on nothing or stopped on something as they closed; and where, near the gripper, the scene "
        "changed in a camera that stood still, with an image of that camera before and after, the gripper's way "
        "drawn as an arrow. It measures and draws, and judges nothing: the node it works for does. Place one "
        "beside a robot_agent node and connect the two; the robot_agent need send it nothing, and you send it "
        "nothing. It moves nothing, calls no model, and ends with done once every node connected to it has ended."
    )
    acts_on_environment = False
    # done: every node connected to it has ended, and it reviewed their actions while they ran.
    outcomes = ("done",)

    async def run(self, ctx: NodeContext) -> Outcome:
        # The actions already ended when it starts are no longer news to anyone.
        seen = {
            action["id"]
            for body in body_names(ctx.session_dir)
            for action in _actions(RobotClient(ctx.session_dir, body)).values()
            if action["status"] not in UNFINISHED
        }
        reviewed = 0
        while not all(peer.state == "ended" for peer in ctx.peers()):
            if not await ctx.wait_for_run_permission():
                raise StopRequested("stop requested")
            for message in await ctx.take_messages():
                logger.info("%s sent a message; this node takes none, and leaves it unread", message.sender)
            running = {peer.node for peer in ctx.peers() if peer.state == "running"}
            for body in body_names(ctx.session_dir):
                robot = RobotClient(ctx.session_dir, body)
                # By sender: the actions that have ended since the last look, of arms the sender acted with.
                ended: dict[str, dict[str, dict[str, Any]]] = {}
                for arm, action in _actions(robot).items():
                    if action["id"] in seen or action["status"] in UNFINISHED:
                        continue
                    seen.add(action["id"])
                    if action.get("node") in running and "started_at" in action:
                        ended.setdefault(action["node"], {})[arm] = action
                if not ended:
                    continue
                # Read after the endings: the snapshot they ended with is published before them.
                after = robot.read_state()["tick"]
                before = max((int(path.name) for path in history_dir(robot.folder).iterdir()
                              if path.name.isdigit() and int(path.name) < after), default=None)
                if before is None:
                    logger.warning("body %s has no snapshot before tick %d to compare with", body, after)
                    continue
                for sender, actions in ended.items():
                    text, image = review(ctx.session_dir, body, actions, before, after)
                    refs = []
                    if image is not None:
                        # Keyed by the first action reviewed: each action is reviewed once.
                        ref = Ref(producer=ctx.node_id, producer_instance=ctx.instance_id, folder="reviews",
                                  key=next(iter(actions.values()))["id"])
                        folder = ctx.ref_dir(ref)
                        folder.mkdir(parents=True, exist_ok=True)
                        image.save(folder / "review.png")
                        refs.append(ref)
                    try:
                        await ctx.send_message(sender, text=text, refs=refs)
                    except NodeError:
                        # The sender has ended meanwhile, or was disconnected: nothing is left to take the review.
                        continue
                    reviewed += 1
            await ctx.wait_for_message(POLL)
        return Outcome("done", f"reviewed {reviewed} action(s); every node connected to it has ended")


def _actions(robot: RobotClient) -> dict[str, dict[str, Any]]:
    """The current action of each arm of the body that has had one, by arm."""
    actions = {arm: robot.read_action(arm) for arm in robot.read_body()["arms"]}
    return {arm: action for arm, action in actions.items() if action is not None}
