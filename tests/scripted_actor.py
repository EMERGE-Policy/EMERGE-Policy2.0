"""A one-command peer for the offline runtime test. No language model is contacted."""

import asyncio
from unittest.mock import Mock, patch

from emerge.graph.node import Node, NodeContext, Outcome
from emerge.nodes.robot_agent.agent import RobotAgent
from robot import RobotClient


class ScriptedActor(Node):
    name = "scripted_actor"
    outcomes = ("received",)
    acts_on_environment = True

    async def run(self, ctx: NodeContext) -> Outcome:
        robot = RobotClient(ctx.session_dir, "demo", ctx.run_id, ctx.node_id)
        robot.send_action({"left": {"action_type": "set_gripper", "parameters": {"gripper": 0}}})
        with patch.object(ctx, "get_model_client", return_value=Mock()):
            agent = RobotAgent(ctx)
        async with asyncio.timeout(20):
            while True:
                await ctx.wait_for_message(timeout=0.2)
                await agent._at_boundary(Mock(run_id=ctx.run_id))
                for message in agent.history.flatten_messages():
                    if message.text.startswith("[From watch]"):
                        assert "possible contact" in message.text
                        assert (ctx.session_dir / message.content[1].path).is_file()
                        return Outcome("received", message.text)
