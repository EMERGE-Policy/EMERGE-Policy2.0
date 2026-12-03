"""The `robot_agent` node type: an agent carrying out one task on the robot, as the main agent wrote it.

The main agent places one instance per task and writes the task in its `task` parameter. The agent inside
(agent.py) works on it until it calls finish, and the node ends with the outcome finish recorded: whether
the result is what the task asked for is for the nodes after it to check.

The nodes the main agent connects to it work for it or carry on after it: the agent sends them requests
and what it knows (tools/nodes.py), and what they send back comes into its conversation (agent.py).

However the node ends, it lets go of the arms it still holds: an arm left held keeps the whole simulation
waiting for it.
"""

from __future__ import annotations

import contextlib

from pydantic import BaseModel, ConfigDict, Field
from robot import ArmHeld, RobotClient, body_names

from emerge.graph.node import Node, NodeContext, Outcome
from emerge.nodes.robot_agent.agent import RobotAgent


class RobotAgentNode(Node):
    name = "robot_agent"
    description = (
        "An agent that does one subtask with one body: it looks at that body's cameras and the state of its arms, "
        "sends actions and looks at the frame after each, step by step, until the task is done or it finds it "
        "cannot be done, then ends with an outcome and a reason. For work that needs looking while acting: "
        "picking, placing, opening, pressing. One instance works one body, the one in body; for work on several "
        "bodies, place an instance per body. It starts knowing its body as it is then and what you write in its "
        "task: it does not see the other bodies, nor what the other nodes of the graph are doing. success means it "
        "judges the task done as asked, failure that it is not, and the reason says what it saw; success is its own judgment. While it works it may ask you "
        "questions and report to you, and you can send it messages. The nodes you connect to it work for it or "
        "carry on after it: it sends them requests when it wants and hands on what it knows, and what they send "
        "back comes into its conversation; connected to one that has ended, it sees how that one ended."
    )
    acts_on_environment = True
    # success: the task is done as asked; failure: it is not, and the reason says why.
    outcomes = ("success", "failure")

    class Params(BaseModel):
        model_config = ConfigDict(extra="forbid")

        body: str = Field(
            min_length=1,
            description=(
                "The body it works with, as list_bodies names it. Its first message gives it every body's "
                "description, and this body's state and camera images as they are when it starts."
            ),
        )
        task: str = Field(
            min_length=1,
            description=(
                "The task, written to the agent. Besides its body, it is all the agent knows of it: the arms to use, "
                "as list_bodies names them; what to do, and when it is done, best by something that can be seen; the "
                "scene when it starts: where the objects to work on are and what they look like, how far earlier "
                "nodes got; and its limits: what not to touch, what to keep clear of, which other body is working "
                "nearby. What to do, not how: how to grasp, put down or judge its own work, the agent knows from "
                "its skills."
            ),
        )

    async def run(self, ctx: NodeContext) -> Outcome:
        assert isinstance(self.params, RobotAgentNode.Params)
        return await RobotAgent(ctx).run(self.params.body, self.params.task)

    async def teardown(self, ctx: NodeContext) -> None:
        for body in body_names(ctx.session_dir):
            robot = RobotClient(ctx.session_dir, body, run=ctx.run_id, node=ctx.node_id)
            for arm in robot.read_body()["arms"]:
                # An arm another node holds is that node's to let go.
                with contextlib.suppress(ArmHeld):
                    robot.release(arm)
