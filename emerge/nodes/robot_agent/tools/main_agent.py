"""Talking with the main agent while the task runs: asking it, and reporting to it.

What the main agent sends the node comes into the conversation by itself, between calls (agent.py).
"""

from __future__ import annotations

from emerge.agent.state import TurnContext
from emerge.agent.tool import Tool, tool
from emerge.nodes.deps import NodeAgentDeps


@tool
async def ask_main_agent(ctx: TurnContext[NodeAgentDeps], question: str) -> str:
    """Ask the main agent what only it can tell, and wait for its answer: what the task means where it is
    unclear, what to do when the scene is not as the task assumed. It answers from what it knows of the whole
    job, without looking at the robot, so ask nothing you can find out yourself.

    Args:
        question: The question, with what it takes to understand it on its own.
    """
    return await ctx.deps.node.ask_main_agent(question)


@tool
async def report_to_main_agent(ctx: TurnContext[NodeAgentDeps], text: str) -> str:
    """Tell the main agent how the task is going, without waiting: a stage reached, a problem found. A report does
    not wake the main agent: it reads the report the next time something else wakes it, such as a node ending,
    and does not answer it. For an answer now, use `ask_main_agent`.

    Args:
        text: What to tell it, in a sentence or two.
    """
    await ctx.deps.node.report_to_main_agent(text)
    return "reported to the main agent"


TOOLS: list[Tool] = [ask_main_agent, report_to_main_agent]
