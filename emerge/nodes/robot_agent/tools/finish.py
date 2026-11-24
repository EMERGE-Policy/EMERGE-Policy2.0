"""Ending the task: `finish` records the outcome the node ends with."""

from __future__ import annotations

from emerge.agent.state import TurnContext
from emerge.agent.tool import Tool, tool
from emerge.exceptions import ToolError
from emerge.graph.node import Outcome
from emerge.nodes.robot_agent.tools import RobotAgentDeps


@tool
def finish(ctx: TurnContext[RobotAgentDeps], outcome: str, reason: str) -> str:
    """End the task with its outcome, once it is done or you have found that it cannot be done: the node ends
    with the outcome and the reason, and the main agent plans the next steps from them. Then reply with one
    line and call no more tools. Calling it again replaces the outcome recorded before.

    Args:
        outcome: success when the task is done as asked, failure when it is not.
        reason: One line of the facts that show it, such as where the object ended up and where the arm stopped.
    """
    outcomes = ctx.deps.node.outcomes
    if outcome not in outcomes:
        raise ToolError(f"{outcome!r} is not an outcome of this task; its outcomes are {list(outcomes)}")
    ctx.deps.outcome = Outcome(outcome, reason)
    return f"recorded outcome {outcome!r}. Now reply with one line, and call no more tools."


TOOLS: list[Tool] = [finish]
