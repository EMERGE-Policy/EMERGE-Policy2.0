"""Middleware hooks around model calls and tool calls.

`wrap_model_call` / `wrap_tool_call` form an onion in registration order; `before_model` and
`after_model` run inside that onion, before/after the actual call. Turn hooks fire exactly once.
"""

from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING

from emerge.agent.context import Compactor, ContextBuilder, RequestBuilder
from emerge.agent.memory import TaskMemory
from emerge.agent.messages import History, strip_thinking
from emerge.agent.state import TurnContext
from emerge.agent.tool import ToolResult
from emerge.models.client import ModelClient
from emerge.models.types import ImagePart, Message, ModelRequest, ModelResponse, TextPart, ToolCall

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


class RecentImages(AgentMiddleware):
    """Sends a request only its most recent images: older ones go as a line naming their file.

    Every image an agent is given (a camera's, one a tool made, one it opened) stays in its history and would
    be sent again with every later request. Once a request would carry `limit` images, all but the latest
    `keep` go as a line naming their file instead; the images after them pile up again, and at `limit` the
    next batch goes the same way. Which images go is decided by their count alone, always the oldest, so
    between two batches every request starts as the one before it and a provider's prompt cache serves it.
    Taking images out one at a time would change the start of every request, and some providers then cache
    nothing of it. The history keeps every image; only what is sent changes, as in Anthropic's computer-use
    demo, which takes its older screenshots out in chunks.

    The preamble (the system text and the global memory, agent/context.py) is left as it is: it must stay
    the same in every request, so its images neither count toward `limit` nor are ever taken out. Every other
    image counts, those a task memory keeps included.

    Anthropic thinking blocks after the first image taken out are dropped, as compaction drops them: a
    thinking block's signature no longer matches once the text before it has changed. A request an agent
    builds outside its loop on the same history (the main agent's side requests) goes through `apply` too,
    so it starts as the loop's requests do.
    """

    def __init__(self, *, limit: int, keep: int) -> None:
        self.limit = limit
        self.keep = keep

    async def before_model(self, ctx: TurnContext, request: ModelRequest) -> ModelRequest | None:
        return self.apply(request)

    def apply(self, request: ModelRequest) -> ModelRequest:
        """`request` as it is sent: with all but its most recent images as lines naming their files."""
        start = request.preamble_messages
        count = sum(len(message.images) for message in request.messages[start:])
        if count < self.limit:
            return request
        batch = self.limit - self.keep
        hidden = (count - self.keep) // batch * batch
        changed = False
        messages: list[Message] = request.messages[:start]
        for message in request.messages[start:]:
            if changed:
                message = strip_thinking(message)
            if hidden and message.images:
                content = []
                for part in message.content:
                    if isinstance(part, ImagePart) and hidden:
                        hidden -= 1
                        # On a line of its own: some providers send a message's text parts run together.
                        part = TextPart(text=f"\n[earlier image, not sent again: {part.path}]")
                    content.append(part)
                message = message.model_copy(update={"content": content})
                changed = True
            messages.append(message)
        return request.model_copy(update={"messages": messages})


class CompactionMiddleware(AgentMiddleware):
    """Compacts the history in `before_model` and records exact usage after every response.

    This is the only middleware allowed to change the history before its end: it replaces older turns
    with a summary followed by the task memory (`Compactor`), drops the images of those turns and strips
    thinking blocks from the turns that stay. `RecentImages` changes only what a request sends of it.
    """

    def __init__(
        self,
        client: ModelClient,
        context: ContextBuilder,
        history: History,
        builder: RequestBuilder,
        *,
        task_memory: TaskMemory,
        max_context_tokens: int,
        compact_threshold: float = 0.8,
        keep_ratio: float = 0.5,
    ) -> None:
        self.history = history
        self.builder = builder
        self.compactor = Compactor(
            client,
            context,
            task_memory=task_memory,
            max_context_tokens=max_context_tokens,
            compact_threshold=compact_threshold,
            keep_ratio=keep_ratio,
        )
        self._sent_messages = 0

    async def before_model(self, ctx: TurnContext, request: ModelRequest) -> ModelRequest | None:
        if self.compactor.over_budget(request) and await self.compactor.compact(self.history, ctx):
            request = self.builder.rebuild(request)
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
