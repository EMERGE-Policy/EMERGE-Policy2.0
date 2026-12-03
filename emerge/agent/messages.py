"""Conversation history grouped into turns.

A turn is one exchange: the input that started it, the assistant messages, the tool calls and
their results. The history is only ever appended to between compactions, and a turn cancelled before it
ends is dropped whole: always the last one, the turn under way.

Compaction (agent/context.py) is the one thing that changes what came before, in one of two ways: it
replaces messages with shorter ones in place (`replace_messages`), or it replaces every message before a
point with one summary, the turn holding that point keeping the messages from it on (`summarize`). The
point may fall inside the turn under way: an agent that works on one task in one turn (a node's) is
compacted all the same, and its turn, still the last one, is the one a cancellation drops; what of it a
summary already took in stays in the summary.

A `HistoryListener` hears every change right after it is made, so a caller can keep a copy of the
conversation elsewhere (the main agent writes it to storage) without the history knowing where.
"""

from collections.abc import Mapping, Sequence
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

from emerge.models.types import Message, NativeItem

_THINKING_TYPES = frozenset({"thinking", "redacted_thinking"})


class HistoryListener(Protocol):
    """Told of each change to a History, in order. Called synchronously, so it must not block."""

    def turn_started(self, turn: int, message: Message) -> None: ...

    def messages_appended(self, turn: int, messages: Sequence[Message]) -> None: ...

    def turn_dropped(self, turn: int) -> None:
        """The last turn, number `turn`, was dropped."""

    def rewritten(self, turns: Sequence["Turn"]) -> None:
        """Compaction rewrote the history: `turns` is all of it, as it is sent from now on."""


class Turn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    messages: list[Message] = Field(default_factory=list)
    # Set on the turn a summary replaced what came before it with: its one message is the summary.
    summary: bool = False


class History:
    def __init__(self) -> None:
        self.turns: list[Turn] = []
        self._listener: HistoryListener | None = None

    def __len__(self) -> int:
        return len(self.turns)

    def set_listener(self, listener: HistoryListener | None) -> None:
        self._listener = listener

    def start_turn(self, message: Message) -> None:
        self.turns.append(Turn(messages=[message]))
        if self._listener is not None:
            self._listener.turn_started(len(self.turns) - 1, message)

    def append_messages_to_current_turn(self, *messages: Message) -> None:
        """Append to the open (last) turn; creates one if the history is empty."""
        if not self.turns:
            self.turns.append(Turn())
        self.turns[-1].messages.extend(messages)
        if self._listener is not None and messages:
            self._listener.messages_appended(len(self.turns) - 1, messages)

    def flatten_messages(self) -> list[Message]:
        return [message for turn in self.turns for message in turn.messages]

    def native_items(self) -> list[NativeItem]:
        # Native items travel attached to the assistant messages that produced them.
        return [item for message in self.flatten_messages() for item in message.native_items]

    def awaiting_tool_results(self) -> bool:
        """Whether the last reply's tool calls are still being answered: until they are, nothing else may go
        into the history, since a provider takes a tool call's result only right after the call."""
        if not self.turns:
            return False
        messages = self.turns[-1].messages
        for index in range(len(messages) - 1, -1, -1):
            if messages[index].role == "assistant":
                answered = {m.tool_call_id for m in messages[index + 1 :] if m.role == "tool"}
                return any(call.id not in answered for call in messages[index].tool_calls)
        return False

    def drop_current_turn(self) -> None:
        """Drop the last turn, the one under way; used to roll back a turn that did not finish."""
        if not self.turns:
            return
        self.turns.pop()
        if self._listener is not None:
            self._listener.turn_dropped(len(self.turns))

    # -- compaction ------------------------------------------------------------------------
    # Both rewrite what came before, so both strip thinking and tell the listener the history as it now is.

    def replace_messages(self, replacements: Mapping[int, Message]) -> None:
        """Replace messages in place, each by its index in `flatten_messages`."""
        index = 0
        for turn in self.turns:
            for position in range(len(turn.messages)):
                if index in replacements:
                    turn.messages[position] = replacements[index]
                index += 1
        self._rewritten()

    def summarize(self, stop: int, summary: Message) -> None:
        """Replace every message before index `stop` of `flatten_messages` with `summary`, alone in a first turn
        marked a summary; the turn that held message `stop` keeps the messages from it on."""
        index = 0
        for number, turn in enumerate(self.turns):
            if index + len(turn.messages) > stop:
                kept = Turn(messages=turn.messages[stop - index :])
                self.turns = [Turn(messages=[summary], summary=True), kept, *self.turns[number + 1 :]]
                break
            index += len(turn.messages)
        else:
            raise ValueError(f"cannot summarize up to message {stop} of {index}: something must stay after it")
        self._rewritten()

    def _rewritten(self) -> None:
        for index, turn in enumerate(self.turns):
            messages = [strip_thinking(message) for message in turn.messages]
            if any(new is not old for new, old in zip(messages, turn.messages)):
                self.turns[index] = turn.model_copy(update={"messages": messages})
        if self._listener is not None:
            self._listener.rewritten(self.turns)


def strip_thinking(message: Message) -> Message:
    """Return the message without thinking / redacted_thinking native items.

    Anthropic validates that a thinking block's signature matches everything before it, so those
    blocks cannot be replayed once the prefix is rewritten, as compaction does. Other native items are kept.
    """
    if message.role != "assistant" or not message.native_items:
        return message
    items = [
        item
        for item in message.native_items
        if not (item.provider == "anthropic" and item.data.get("type") in _THINKING_TYPES)
    ]
    if len(items) == len(message.native_items):
        return message
    return message.model_copy(update={"native_items": items})
