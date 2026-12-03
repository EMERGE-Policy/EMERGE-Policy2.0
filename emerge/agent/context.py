"""The preamble every request starts with, runtime-info injection, and the compaction that rewrites the
history.

Everything here exists to keep the request prefix stable: the preamble (the system text, then the global
memory) and the tool list are built once and reused, history is only appended to, and compaction is the
single operation that changes what came before.

Compaction keeps every agent's requests short, the same way for all of them (`Compactor`). A step is one reply
of the agent with what came back to it: its tool calls' results and the messages that arrived before its next
reply. Once a request would pass `at_tokens`, compaction rewrites what lies before the last `keep_steps` steps,
in the first of two ways that frees at least `min_freed_tokens`:

    clearing     each tool result is cut down to what its tool keeps of an old result (`Tool.old_result`), below
                 a note naming the call, and each image of a message becomes its path in that message's text:
                 what an agent looked at can be looked at again, and its own words and calls all stay
    summarizing  everything up to there becomes one message: the history's opening message (the task as it was
                 given) word for word, then a summary the model writes, then the task memory

Clearing comes first because it costs no model call and loses nothing the agent said or asked for; a summary
reads well but drops what it leaves out, and is written only once clearing has nothing left to free. The summary
is asked for with the very request the agent was about to send, a request for it at the end and tools turned
off, so it reuses the provider's cache of the whole conversation. Either way the rewritten prefix is sent
afresh once, missing the cache; the minimum keeps that cost worth it. The preamble and the tool list are never
touched.
"""

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Literal

from emerge.agent.memory import TaskMemory
from emerge.agent.messages import History
from emerge.agent.state import TurnContext
from emerge.agent.tool import Toolset
from emerge.config import CompactionConfig
from emerge.exceptions import ModelError
from emerge.models.client import ModelClient
from emerge.models.types import ImagePart, Message, ModelRequest, ModelResponse, Part, StreamDone, TextPart, ToolSpec
from emerge.models.usage import estimate_tokens

Instruction = str | Callable[[], str]

COMPACT_PROMPT = Path(__file__).resolve().parent / "prompts" / "compact.md"
SUMMARY_PREFIX = "[Earlier conversation, compacted]\n\n"
# How a cleared tool result starts: it is not cleared again.
CLEARED = "[Cleared to save room: "
# The fewest tokens clearing one message must free: a smaller one is left as it is.
_WORTH_CLEARING = 50

# What one compaction did.
Compaction = Literal["cleared", "summarized"]


class ContextBuilder:
    """Builds the preamble every request starts with: the system text, combined from ordered instruction
    fragments, then the message of the global memory (agent/memory.py), when there is one.

    The preamble is cached: it is built on first use and rebuilt only after a compaction summary, when files such
    as AGENTS.md or the global memory may have changed. `preamble` starts from one built earlier instead, e.g.
    the one a reopened conversation was sent with, which stays in use until the next summary.
    """

    def __init__(
        self,
        instructions: Sequence[Instruction] = (),
        *,
        global_memory: Callable[[], Message | None],
        runtime_info: Callable[[], str] | None = None,
        preamble: Sequence[Message] | None = None,
    ) -> None:
        self.instructions = list(instructions)
        self.global_memory = global_memory
        self.runtime_info = runtime_info
        self._preamble: tuple[Message, ...] | None = tuple(preamble) if preamble is not None else None
        self._last_info: str | None = None

    def get_preamble(self) -> tuple[Message, ...]:
        if self._preamble is None:
            self._preamble = self._build()
        return self._preamble

    def rebuild_preamble(self) -> tuple[Message, ...]:
        # Compaction dropped the old runtime-info messages, so the next request appends the current one again.
        self._last_info = None
        self._preamble = self._build()
        return self._preamble

    def append_runtime_info(self, history: History) -> bool:
        """Append the runtime info as a message when it changed since the last append.

        It is written into the history so later requests replay it verbatim; previous appends are
        never removed, only compaction drops them.
        """
        if self.runtime_info is None:
            return False
        text = self.runtime_info().strip()
        if not text or text == self._last_info:
            return False
        self._last_info = text
        history.append_messages_to_current_turn(Message.user(text))
        return True

    def _build(self) -> tuple[Message, ...]:
        parts: list[str] = []
        for item in self.instructions:
            text = (item() if callable(item) else item).strip()
            if text:
                parts.append(text)
        system = "\n\n".join(parts)
        messages = [Message.system(system)] if system else []
        memory = self.global_memory()
        if memory is not None:
            messages.append(memory)
        return tuple(messages)


class RequestBuilder:
    """Builds the model request from the cached preamble, the history and the fixed tool list.

    Prefix stability depends on this being the only place a request is assembled: the preamble and
    tool specs are the same objects on every call, and the messages grow only at the end.
    """

    def __init__(self, context: ContextBuilder, history: History, tools: Sequence[ToolSpec] = ()) -> None:
        self.context = context
        self.history = history
        self.tools = list(tools)

    def build(self) -> ModelRequest:
        preamble = self.context.get_preamble()
        return ModelRequest(
            messages=[*preamble, *self.history.flatten_messages()],
            tools=list(self.tools),
            preamble_messages=len(preamble),
        )

    def rebuild(self, request: ModelRequest) -> ModelRequest:
        """Refresh messages and tools after compaction changed the history, keeping per-request overrides."""
        fresh = self.build()
        return request.model_copy(
            update={"messages": fresh.messages, "tools": fresh.tools, "preamble_messages": fresh.preamble_messages}
        )


class Compactor:
    """Keeps an agent's requests under `settings.at_tokens` by rewriting its history (module docstring).

    `tools` are the agent's, for what each keeps of an old result; `task_memory` is the agent's, when it has
    one, and follows a summary word for word, images included. A summary request goes through `client`, which
    marks its events `compaction`. The exact size of the last request is kept to size the next one.
    """

    def __init__(
        self,
        client: ModelClient,
        context: ContextBuilder,
        tools: Toolset,
        settings: CompactionConfig,
        *,
        task_memory: TaskMemory | None,
    ) -> None:
        self.client = client.for_side("compaction")
        self.context = context
        self.tools = tools
        self.settings = settings
        self.task_memory = task_memory
        # Exact count for the prefix as it stood at the last request: (messages sent, input tokens).
        self._measured: tuple[int, int] | None = None

    def over_budget(self, request: ModelRequest) -> bool:
        return self.estimate_input_tokens(request) > self.settings.at_tokens

    def estimate_input_tokens(self, request: ModelRequest) -> int:
        """Exact count for the last measured prefix, plus an estimate for what was appended since."""
        if self._measured is not None and len(request.messages) >= self._measured[0]:
            sent, tokens = self._measured
            tail = estimate_tokens(request.messages[sent:])
            return tokens + tail
        return estimate_tokens(request.messages, request.tools, request.native_items)

    def record_usage(self, message_count: int, input_tokens: int) -> None:
        """Store the exact count of the request that just returned.

        `message_count` is how many messages that request sent (the system message included), so
        later calls only estimate what was appended after it.
        """
        if input_tokens > 0:
            self._measured = (message_count, input_tokens)

    def forget_usage(self) -> None:
        """The measured prefix was rewritten or rolled back; its count cannot size a later request."""
        self._measured = None

    async def compact(self, history: History, request: ModelRequest, ctx: TurnContext) -> tuple[Compaction, int] | None:
        """Rewrite what lies before the last `keep_steps` steps of `history`, clearing it or else summarizing it,
        whichever frees at least `min_freed_tokens` first; `request` is the one about to be sent from it. Returns
        what was done and about how many tokens it took out, None when neither frees enough."""
        messages = history.flatten_messages()
        replies = [index for index, message in enumerate(messages) if message.role == "assistant"]
        if len(replies) <= self.settings.keep_steps:
            return None
        stop = replies[-self.settings.keep_steps]
        first = history.turns[0]
        # A summary is left as it is: the task memory in it is kept word for word, images included.
        cleared = self._cleared(messages[:stop], start=1 if first.summary else 0)
        freed = sum(estimate_tokens([messages[index]]) - estimate_tokens([new]) for index, new in cleared.items())
        if freed >= self.settings.min_freed_tokens:
            history.replace_messages(cleared)
            self.forget_usage()
            return "cleared", freed
        # The opening stays word for word; everything else before `stop` is what a summary would free.
        if estimate_tokens(messages[1:stop]) < self.settings.min_freed_tokens:
            return None
        prompt = COMPACT_PROMPT.read_text(encoding="utf-8").replace("{keep_steps}", str(self.settings.keep_steps))
        messages_asked = [*request.messages, Message.user(prompt)]
        response = await call_model(
            self.client, request.model_copy(update={"messages": messages_asked, "tool_choice": "none"})
        )
        ctx.record_usage(response.usage)
        summary = response.message.text.strip()
        if not summary:
            return None
        # A summary's first part is the opening it kept.
        opening = first.messages[0].content[0] if first.summary else TextPart(text=messages[0].text)
        memory = self.task_memory
        parts: list[Part] = [opening, TextPart(text=f"{SUMMARY_PREFIX}{summary}")]
        if memory is not None:
            parts += [TextPart(text=f"\n\n{memory.render()}"), *(ImagePart(path=path) for path in memory.images())]
        compacted = Message(role="user", content=parts)
        history.summarize(stop, compacted)
        # The preamble is read again: files such as AGENTS.md or the global memory may have changed.
        self.forget_usage()
        self.context.rebuild_preamble()
        return "summarized", estimate_tokens(messages[:stop]) - estimate_tokens([compacted])

    def _cleared(self, messages: Sequence[Message], *, start: int) -> dict[int, Message]:
        """The messages from `start` on that clearing rewrites, by index, each as it becomes: a tool result as what
        its tool keeps of an old one below a note naming the call, any other message with its images turned into
        their paths."""
        calls = {call.id: call for message in messages for call in message.tool_calls}
        cleared: dict[int, Message] = {}
        for index, message in enumerate(messages[start:], start=start):
            images = [part.path for part in message.images]
            listed = f"; its images: {', '.join(images)}" if images else ""
            if message.role == "tool" and not message.text.startswith(CLEARED):
                call = calls[message.tool_call_id]
                new = Message.tool(message.tool_call_id, f"{CLEARED}what this {call.name} call returned{listed}]")
                # Only a result worth clearing reaches its tool's old_result: a short one (an error, a note) is left.
                if estimate_tokens([message]) - estimate_tokens([new]) < _WORTH_CLEARING:
                    continue
                tool = self.tools.get(call.name)
                if tool is not None and tool.old_result is not None:
                    kept = tool.old_result(call.arguments, message.text)
                    text = f"{CLEARED}the rest of what this {call.name} call returned{listed}]\n{kept}"
                    new = Message.tool(message.tool_call_id, text)
            elif message.role == "user" and images:
                note = TextPart(text=f"\n[Its images, cleared to save room: {', '.join(images)}]")
                parts = [part for part in message.content if not isinstance(part, ImagePart)]
                new = message.model_copy(update={"content": [*parts, note]})
            else:
                continue
            cleared[index] = new
        return cleared


async def call_model(client: ModelClient, request: ModelRequest, *, stream: bool = True) -> ModelResponse:
    """One model call. Both ways send the same streamed request and emit the same token events."""
    if not stream:
        return await client.generate(request)
    response: ModelResponse | None = None
    async for event in client.stream(request):
        if isinstance(event, StreamDone):
            response = event.response
    if response is None:
        raise ModelError("model stream ended without a response")
    return response
