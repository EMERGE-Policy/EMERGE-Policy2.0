"""Talking with the nodes connected to it: sending them messages, requests above all, and waiting for theirs.

What they send back comes into the conversation by itself, between calls (agent.py), headed with who sent it; so
does a note on which nodes are connected to it and what a request to each holds, whenever that changes. Waiting
takes no model call: `wait_for_message` returns once something has come. While it waits, the arms the node holds
without an action are let go, so that the simulation, which waits for every held arm to have one, goes on for the
others, the node it waits for included; they are held again when the wait ends.
"""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field
from robot import RobotClient, body_names

from emerge.agent.state import TurnContext
from emerge.agent.tool import Tool, tool
from emerge.nodes.deps import NodeAgentDeps

# The longest a wait may last, in seconds.
MAX_WAIT = 300


@tool
async def send_to_node(
    ctx: TurnContext[NodeAgentDeps],
    node: str,
    request: dict[str, Any] | None = None,
    text: str = "",
    tick: int | None = None,
) -> str:
    """Send a message to a node connected to you, without waiting for its answer: what it sends back comes as a
    message headed [From <node>], between your calls, often within seconds. The note headed [Connected to you] says
    which nodes are connected to you, what each one does, whether it has started, and what a request to it holds.
    A node that has not started gets the message first thing when it starts: that is how you hand what you know on
    to a node that carries on after you. A node that takes requests takes only those: a message to it without one,
    or with one that lacks or mistypes a field, is refused at once, with why; so is one to a node that has ended.

    Every message costs the node that reads it a model call: one that changes nothing for it (an acknowledgement,
    that you are still where you were, what it sees in its own images) costs it that all the same. A message waits
    for no answer, so it can go in the same reply as an action.

    Args:
        node: The node to send to, as [Connected to you] names it.
        request: The request, with the fields its entry in [Connected to you] lists; for a node that takes requests.
        text: Words for the node, if it reads them.
        tick: Optional observation tick the message is about, when it comes from a snapshot or a message
            that named one. It is not the delivery time; omit it for a message not about an observation.
    """
    await ctx.deps.node.send_message(node, text=text, data=request, tick=tick)
    return f"sent to {node}; what it sends back comes as a message headed [From {node}]"


@tool
async def wait_for_message(
    ctx: TurnContext[NodeAgentDeps], seconds: Annotated[float, Field(gt=0, le=MAX_WAIT)]
) -> str:
    """Wait until a node connected to you or the main agent sends you something, or a node connected to you starts
    or ends, `seconds` at most, without spending model calls on looking again and again. What came follows at once,
    as messages do. While you wait, the arms you hold without an action are let go, so that the simulation does not
    stand still for you and the other nodes' actions run; they keep their last command, so a closed gripper keeps
    holding, and you hold them again when the wait ends. Returns at once when something is already waiting.

    Args:
        seconds: How long to wait at most.
    """
    deps = ctx.deps
    clients = [RobotClient(deps.session_dir, body, run=deps.run_id, node=deps.node_id)
               for body in body_names(deps.session_dir)]
    idle = [(client, arm) for client in clients for arm in client.held_without_action()]
    for client, arm in idle:
        client.release(arm)
    try:
        came = await deps.node.wait_for_message(seconds)
    finally:
        for client, arm in idle:
            client.hold(arm)
    return "something came; it follows" if came else f"nothing came in {seconds:g} s"


TOOLS: list[Tool] = [send_to_node, wait_for_message]
