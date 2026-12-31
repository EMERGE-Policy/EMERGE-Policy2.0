"""`ScriptedOperatorNode`: an operating node without a model, for testing the nodes that work for one.

It holds its arm and sends the actions of its `steps` one after another, as a robot_agent would, waiting for each
to end; after each it waits, `wait` seconds at most, for a message from a node connected to it, holding the arm
meanwhile so that the world waits too. What it sent, how each action ended, what came back and how long it took,
and the images its refs hold, go to `operator.json` in its artifacts folder. It ends with success once every step
has had its message, failure otherwise.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from pydantic import BaseModel, ConfigDict
from robot import RobotClient
from robot.base.protocol.actions import UNFINISHED

from emerge.graph.node import Node, NodeContext, Outcome

# Seconds between two looks at whether an action has ended.
_POLL = 0.05


class ScriptedOperatorNode(Node):
    name = "scripted_operator"
    description = "Sends a fixed list of actions to one arm, one after another, and keeps what comes back after each."
    acts_on_environment = True
    outcomes = ("success", "failure")

    class Params(BaseModel):
        model_config = ConfigDict(extra="forbid")

        body: str
        arm: str
        # Each step's action: {"action_type", "parameters"}.
        steps: list[dict[str, Any]]
        wait: float = 20.0

    async def run(self, ctx: NodeContext) -> Outcome:
        assert isinstance(self.params, ScriptedOperatorNode.Params)
        params = self.params
        robot = RobotClient(ctx.session_dir, params.body, run=ctx.run_id, node=ctx.node_id)
        robot.hold(params.arm)
        record = []
        for step in params.steps:
            robot.send_action({params.arm: step})
            while robot.read_action(params.arm)["status"] in UNFINISHED:
                await asyncio.sleep(_POLL)
            ended = time.monotonic()
            action = robot.read_action(params.arm)
            messages: list[dict[str, Any]] = []
            while not messages and time.monotonic() - ended < params.wait:
                await ctx.wait_for_message(params.wait)
                for message in await ctx.take_messages():
                    images = [str(path) for ref in message.refs for path in sorted(ctx.ref_dir(ref).iterdir())]
                    messages.append({"sender": message.sender, "text": message.text, "images": images,
                                     "after_seconds": time.monotonic() - ended})
            record.append({"step": step, "action": action, "messages": messages})
        robot.release(params.arm)
        (ctx.artifacts_dir / "operator.json").write_text(json.dumps(record, indent=2, ensure_ascii=False))
        if all(entry["messages"] for entry in record):
            return Outcome("success", f"every one of {len(record)} step(s) had its message")
        return Outcome("failure", "a step had no message")
