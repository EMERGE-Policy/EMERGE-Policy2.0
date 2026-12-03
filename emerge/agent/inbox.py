"""The main agent's inbox: what waits for it, in what order, and what wakes it.

Three kinds of items come in:

- `user`: a message from the user.
- `control`: the record of a command the user gave through the control channel. The command itself
  was carried out at once by control.py; only the record waits here, so the model learns of it.
- `notice`: a run notification from `runtime.feedback`: a node ended (with its outcome and reason,
  or its state and error), a node can never start, the graph went idle, or a node reported. Nodes'
  other state changes, new port messages and custom node events never come here.

A node's question never comes here either: it is answered on the side, and neither it nor its answer
enters the conversation (see agent.py).

User messages and control records wake the agent; a notice wakes it only when `runtime.feedback`
says so (the graph went idle, or a node ended while another still runs). The other notices wait,
without waking it, for whatever wakes it next. While it works, items wait for the next boundary
where messages may be added (before a model call) and enter the running turn there, all at once.
Either way they enter in priority order: the control records as one message, each user message as
itself, and all notices merged into one message, so a burst of notices costs one model call instead
of one each. The inbox itself is not kept: a user message is in storage as well until it reaches the
conversation (agent.py), while the other items are gone once the session closes.

The intent counter goes up by one for every user message and every control command, never for a
notice. The main agent refuses any tool call the model made before the counter last moved: better
to stop one change too many (the user only asked about progress) than to carry out one the user has
just overruled.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from emerge.models.types import Message

InboxKind = Literal["control", "user", "notice"]

_PRIORITY: dict[str, int] = {"control": 0, "user": 1, "notice": 2}


@dataclass(frozen=True, slots=True)
class InboxItem:
    kind: InboxKind
    text: str
    # The user's message as given, images included; None for the other kinds.
    message: Message | None = None
    run_id: str | None = None
    # The row in Storage.pending_inputs holding a user message until it reaches the conversation.
    pending_seq: int | None = None


class Inbox:
    def __init__(self, intent: int = 0) -> None:
        self._items: list[InboxItem] = []
        self._intent = intent
        # Set while an item that wakes the agent is waiting.
        self._waking = asyncio.Event()

    @property
    def intent(self) -> int:
        """User messages and control commands received so far in this session."""
        return self._intent

    @property
    def waking(self) -> bool:
        """Whether an item that wakes the agent is waiting."""
        return self._waking.is_set()

    def put_user(self, message: Message, *, pending_seq: int | None = None, counted: bool = True) -> None:
        """`counted=False` for a message counted already, e.g. one kept while the session was closed."""
        if counted:
            self._intent += 1
        self._put(InboxItem("user", message.text, message=message, pending_seq=pending_seq), wakes=True)

    def put_control(self, text: str, *, run_id: str | None = None) -> None:
        self._intent += 1
        self._put(InboxItem("control", text, run_id=run_id), wakes=True)

    def put_notice(self, text: str, *, run_id: str, wakes: bool) -> None:
        self._put(InboxItem("notice", text, run_id=run_id), wakes=wakes)

    def take(self) -> list[InboxItem]:
        """Everything waiting, waking or not, highest priority first and in arrival order within a priority."""
        items = sorted(self._items, key=lambda item: _PRIORITY[item.kind])
        self._items.clear()
        self._waking.clear()
        return items

    async def wait(self) -> None:
        """Sleep until an item that wakes the agent is waiting."""
        await self._waking.wait()

    def _put(self, item: InboxItem, *, wakes: bool) -> None:
        self._items.append(item)
        if wakes:
            self._waking.set()


def to_messages(items: Sequence[InboxItem]) -> list[Message]:
    """The messages taken items enter the conversation as, in the order given (see `Inbox.take`)."""
    messages: list[Message] = []
    controls = [item for item in items if item.kind == "control"]
    if controls:
        lines = ["[Control channel] Done directly by the user, not through you. Do not undo it unless asked:"]
        lines += [_bullet(item.text) for item in controls]
        messages.append(Message.user("\n".join(lines)))
    messages += [item.message or Message.user(item.text) for item in items if item.kind == "user"]
    notices = [item for item in items if item.kind == "notice"]
    if notices:
        runs = {item.run_id for item in notices}
        single = next(iter(runs)) if len(runs) == 1 else None
        lines = [f"[Run notifications{f': run {single}' if single else ''}]"]
        lines += [_bullet(item.text if single else f"run {item.run_id}: {item.text}") for item in notices]
        messages.append(Message.user("\n".join(lines)))
    return messages


def _bullet(text: str) -> str:
    first, *rest = text.strip().splitlines() or [""]
    return "\n".join([f"- {first}", *(f"  {line}" for line in rest)])
