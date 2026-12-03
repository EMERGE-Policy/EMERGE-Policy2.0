"""The `verify` node type: whether something holds in the scene as it is now, judged by looking alone.

The main agent writes what should hold in the `claim` parameter. Taking the scene costs no model call: the node
reads, for every body, where its base stands, and what the library's `read_state` and `read_observation` give,
and sends it with the claim as the first message, every camera's image in it. The model then has two tools,
the library's `locate_pixels` and its own `verdict`, and at most three calls: `_RequireTool` makes every reply
call a tool, and leaves the third only `verdict`. Once the verdict is recorded the turn is closed, with no
further call, and the node ends with its outcome.

It is lighter than a `robot_agent` on purpose: no global memory, skills or task memory, nothing to ask or tell
the main agent, no arm held, so nothing to let go of at the end. Its requests carry a cache key of their own,
its history is compacted as every agent's is (three calls stay far below where that starts), and its events go
out through the node's emitter, as a robot agent's do. A pause holds it between calls; a stop cancels the turn
wherever it is, a model call included, as in a `robot_agent` node.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, Field
from robot import RobotClient, body_names

from emerge.agent.context import Compactor, ContextBuilder, RequestBuilder
from emerge.agent.loop import AgentLoop
from emerge.agent.messages import History
from emerge.agent.middleware import AgentMiddleware, CompactionMiddleware, MiddlewareChain, PromptCacheKey
from emerge.agent.state import TurnContext, TurnLimits
from emerge.agent.tool import Toolset, tool
from emerge.exceptions import NodeError, StopRequested
from emerge.graph.node import Node, NodeContext, Outcome
from emerge.models.types import Message, ModelRequest
from emerge.nodes.deps import NodeAgentDeps
from emerge.tools_library import robot as library_robot
from emerge.tools_library import rounded

SYSTEM_PROMPT = Path(__file__).resolve().parent / "prompts" / "system.md"

# The outcomes a check ends with, as `verdict` takes them.
Verdict = Literal["success", "failure", "unclear"]
# The model calls a check makes at most; the last can only give the verdict.
_MAX_CALLS = 3
# How often a check at work looks whether the node is to stop, in seconds.
_STOP_POLL = 0.2


class VerifyNode(Node):
    name = "verify"
    description = (
        "Checks, by looking, whether something holds in the scene as it is now. It reads the latest images of "
        "every body's cameras, locates a few points on them when it needs to measure, and answers within three "
        "model calls. It moves nothing, so it sees only what the cameras show now: what is hidden behind a gripper "
        "or out of view comes out unclear. Write in claim what should hold, in terms that can be seen (the long "
        "board lies across both pillars, both ends resting on them, level), with a tolerance if the user gave one; "
        "not how to check it. success: it holds; failure: it does not, and the reason says what is off; unclear: "
        "the images do not show it, and the reason says what cannot be seen."
    )
    acts_on_environment = False
    # success: it holds; failure: it does not; unclear: the images do not show it.
    outcomes = get_args(Verdict)

    class Params(BaseModel):
        model_config = ConfigDict(extra="forbid")

        claim: str = Field(
            min_length=1,
            description=(
                "What should hold in the scene now, in terms that can be seen, with a tolerance if the user gave one."
            ),
        )

    async def run(self, ctx: NodeContext) -> Outcome:
        assert isinstance(self.params, VerifyNode.Params)
        deps = NodeAgentDeps(ctx)
        turn_context = TurnContext.create(ctx.session_dir, deps=deps, run_id=ctx.run_id)
        text = f"[Claim to check]\n{self.params.claim}"
        images: list[str] = []
        for body in body_names(ctx.session_dir):
            # As the tools give them to a model that calls them, so the model reads them as it would its own calls.
            state = await library_robot.read_state.invoke({"body": body}, turn_context)
            observation = await library_robot.read_observation.invoke({"body": body}, turn_context)
            base_pose = rounded(RobotClient(ctx.session_dir, body).read_body()["base_pose"])
            text += (
                f"\n\n[Body {body}]\nbase pose in the world, [x, y, z, qw, qx, qy, qz] (metres): {base_pose}\n"
                f"state: {state.content}\nobservation: {observation.content}"
            )
            images += observation.images
        history = History()
        tools = Toolset([library_robot.locate_pixels, verdict])
        context = ContextBuilder([SYSTEM_PROMPT.read_text(encoding="utf-8")], global_memory=lambda: None)
        client = ctx.get_model_client()
        builder = RequestBuilder(context, history, tools.specs())
        compactor = Compactor(client, context, tools, ctx.config.agent.compaction, task_memory=None)
        loop = AgentLoop(
            client,
            tools,
            builder,
            history,
            MiddlewareChain(
                [
                    PromptCacheKey(deps.cache_key),
                    # Before _RequireTool: a compaction rebuilds the request with every tool, which it then narrows.
                    CompactionMiddleware(compactor, history, builder, callbacks=ctx.emitter),
                    _RequireTool(),
                ]
            ),
            TurnLimits(max_iterations=_MAX_CALLS),
            callbacks=ctx.emitter,
        )

        async def at_boundary(_: TurnContext) -> None:
            # Before every model call and tool call: hold while paused, end on a stop, close once the verdict is in.
            if not await ctx.wait_for_run_permission():
                raise StopRequested("stop requested")
            if deps.outcome is not None:
                loop.close_turn()

        first = Message.user(text, images=images)
        turn = asyncio.create_task(loop.run_turn(first, turn_context, boundary_hook=at_boundary))
        # A stop cancels the turn wherever it is, a model call included, instead of waiting for its next boundary.
        while not turn.done():
            await asyncio.wait({turn}, timeout=_STOP_POLL)
            if not turn.done() and not await ctx.wait_for_run_permission():
                turn.cancel()
        if turn.cancelled():
            raise StopRequested("stop requested while the check was at work")
        result = turn.result()
        if deps.outcome is None:
            raise NodeError(
                f"the check ended without a verdict ({result.finish_reason}); its last words: {result.text!r}"
            )
        return deps.outcome


@tool
def verdict(ctx: TurnContext[NodeAgentDeps], outcome: Verdict, reason: str) -> str:
    """Give the verdict; the node ends with it.

    Args:
        outcome: success when it holds, failure when it does not, unclear when the images do not show it.
        reason: One or two lines of what you saw, with the numbers that decide it, such as how far the centres
            are apart or which end does not rest on its support.
    """
    ctx.deps.outcome = Outcome(outcome, reason)
    return f"recorded verdict {outcome!r}"


class _RequireTool(AgentMiddleware):
    """Makes every reply call a tool, and leaves the last reply a check has only `verdict`."""

    async def before_model(self, ctx: TurnContext, request: ModelRequest) -> ModelRequest:
        # A check is one turn on a history of its own: the replies in the request are the calls made so far.
        replies = sum(message.role == "assistant" for message in request.messages)
        tools = [verdict.spec] if replies == _MAX_CALLS - 1 else request.tools
        return request.model_copy(update={"tools": tools, "tool_choice": "required"})
