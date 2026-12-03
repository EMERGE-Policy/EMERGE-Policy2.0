"""Middleware hooks around model calls and tool calls.

`wrap_model_call` / `wrap_tool_call` form an onion in registration order; `before_model` and
`after_model` run inside that onion, before/after the actual call. Turn hooks fire exactly once.
"""

from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING

from emerge.agent.context import Compactor, RequestBuilder
from emerge.agent.messages import History
from emerge.agent.state import TurnContext
from emerge.agent.tool import ToolResult
from emerge.callbacks import EventEmitter
from emerge.events import Event, EventType
from emerge.models.types import ModelRequest, ModelResponse, ToolCall

if TYPE_CHECKING:
    from emerge.agent.loop import TurnResult

ModelHandler = Callable[[TurnContext, ModelRequest], Awaitable[ModelResponse]]
ToolHandler = Callable[[TurnContext, ToolCall], Awaitable[ToolResult]]


class AgentMiddleware:
    """Base class: every hook is optional. Subclasses override only what they need."""

    async def on_turn_start(self, ctx: TurnContext) -> None:
        pass

    async def on_turn_end(self, ctx: TurnContext, result: "TurnResult") -> None:
        pass

    async def before_model(self, ctx: TurnContext, request: ModelRequest) -> ModelRequest | None:
        """Return a replacement request, or None to leave it unchanged."""
        return None

    async def after_model(self, ctx: TurnContext, response: ModelResponse) -> ModelResponse | None:
        return None

    async def wrap_model_call(self, ctx: TurnContext, request: ModelRequest, handler: ModelHandler) -> ModelResponse:
        return await handler(ctx, request)

    async def wrap_tool_call(self, ctx: TurnContext, call: ToolCall, handler: ToolHandler) -> ToolResult:
        return await handler(ctx, call)


class MiddlewareChain:
    def __init__(self, middlewares: Sequence[AgentMiddleware] = ()) -> None:
        self.middlewares = list(middlewares)

    async def notify_turn_start(self, ctx: TurnContext) -> None:
        for middleware in self.middlewares:
            await middleware.on_turn_start(ctx)

    async def notify_turn_end(self, ctx: TurnContext, result: "TurnResult") -> None:
        for middleware in self.middlewares:
            await middleware.on_turn_end(ctx, result)

    async def model_call(self, ctx: TurnContext, request: ModelRequest, core: ModelHandler) -> ModelResponse:
        async def inner(ctx: TurnContext, request: ModelRequest) -> ModelResponse:
            for middleware in self.middlewares:
                replacement = await middleware.before_model(ctx, request)
                if replacement is not None:
                    request = replacement
            response = await core(ctx, request)
            for middleware in reversed(self.middlewares):
                replacement = await middleware.after_model(ctx, response)
                if replacement is not None:
                    response = replacement
            return response

        handler = inner
        for middleware in reversed(self.middlewares):
            handler = _wrap_model(middleware, handler)
        return await handler(ctx, request)

    async def tool_call(self, ctx: TurnContext, call: ToolCall, core: ToolHandler) -> ToolResult:
        handler = core
        for middleware in reversed(self.middlewares):
            handler = _wrap_tool(middleware, handler)
        return await handler(ctx, call)


def _wrap_model(middleware: AgentMiddleware, next_handler: ModelHandler) -> ModelHandler:
    async def handler(ctx: TurnContext, request: ModelRequest) -> ModelResponse:
        return await middleware.wrap_model_call(ctx, request, next_handler)

    return handler


def _wrap_tool(middleware: AgentMiddleware, next_handler: ToolHandler) -> ToolHandler:
    async def handler(ctx: TurnContext, call: ToolCall) -> ToolResult:
        return await middleware.wrap_tool_call(ctx, call, next_handler)

    return handler


class PromptCacheKey(AgentMiddleware):
    """Marks every request of one agent with a cache key of its own, so its requests come back to where their
    prefix is cached.

    A provider that keys its cache routes a request by its first tokens and the key. Agents of one kind start
    alike (the same system text, the same tools), and without keys their requests all go one way; once they come
    faster than one place serves, the rest go where only that shared start is cached (measured: robot agent nodes
    without a key reused 2k of a 20k prefix in 50 of 123 calls; the main agent with one missed 3 of 60). So each
    agent has its own key: the main agent its conversation's id, an agent inside a node the conversation and its
    instance (`NodeAgentDeps.cache_key`). Each provider decides what the key becomes: OpenAI sends it as
    `prompt_cache_key`, Anthropic needs none. A request an agent builds outside its loop on the same history (the
    main agent's side requests) goes through `apply` too.
    """

    def __init__(self, key: str) -> None:
        self.key = key

    async def before_model(self, ctx: TurnContext, request: ModelRequest) -> ModelRequest | None:
        return self.apply(request)

    def apply(self, request: ModelRequest) -> ModelRequest:
        """`request` marked with the key."""
        return request.model_copy(update={"cache_key": self.key})


class CompactionMiddleware(AgentMiddleware):
    """Compacts the history in `before_model` and records exact usage after every response (`Compactor`).

    This is the only middleware allowed to change the history before its end. Every agent's loop takes one, the
    main agent's and those inside nodes alike, after its `PromptCacheKey`, so that a summary request carries the
    agent's cache key, and before any middleware that changes the request's tools, since a compaction rebuilds the
    request with all of them. Each compaction goes out as an `agent.compacted` event through `callbacks`.
    """

    def __init__(
        self,
        compactor: Compactor,
        history: History,
        builder: RequestBuilder,
        *,
        callbacks: EventEmitter | None,
    ) -> None:
        self.compactor = compactor
        self.history = history
        self.builder = builder
        self.callbacks = callbacks
        self._sent_messages = 0

    async def before_model(self, ctx: TurnContext, request: ModelRequest) -> ModelRequest | None:
        compactor = self.compactor
        if compactor.over_budget(request):
            before = compactor.estimate_input_tokens(request)
            done = await compactor.compact(self.history, request, ctx)
            if done is not None:
                request = self.builder.rebuild(request)
                if self.callbacks is not None:
                    how, freed = done
                    payload = {"how": how, "before": before, "freed": freed}
                    event = Event(type=EventType.AGENT_COMPACTED, run_id=ctx.run_id, payload=payload)
                    self.callbacks.emit_nowait(event)
        self._sent_messages = len(request.messages)
        # Return the request: compaction changed the history, and this call must send the new prefix.
        return request

    async def after_model(self, ctx: TurnContext, response: ModelResponse) -> ModelResponse | None:
        # Reuse the measured prefix during a multi-tool turn too, not only in the next turn.
        self.compactor.record_usage(self._sent_messages, response.usage.input_tokens)
        return None

    async def on_turn_end(self, ctx: TurnContext, result: "TurnResult") -> None:
        if result.finish_reason == "cancelled":
            # The loop dropped the turn. A later request with the same message count is not the
            # measured prefix; reusing its size could cause unnecessary compaction and cache loss.
            self.compactor.forget_usage()
