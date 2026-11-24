"""Permission modes: whether the main agent waits for the user before a call that acts on the real world.

Two modes, one per conversation; the workspace's `agent.permission_mode` is the one a conversation starts in:

    ask    a call of a tool that `needs_approval` (agent/tool.py) waits for the user: allow it this time,
           allow that tool for the rest of the conversation, or deny it. With nobody to ask (no interface,
           as when running headless) it is denied.
    full   every call runs at once; nobody is asked.

As in Claude Code's default and bypass-permissions modes and the OpenAI Agents SDK's `needs_approval`: the
tool says whether a call needs approval and what to show the user, the mode says whether anyone is asked,
and the interface asks. `Approver` is how it asks: the main agent calls it with what the call would do and
waits for the answer, while everything else (the interface, the inbox, the runtime) carries on. A denied call
does not run, and the model is told the user declined it.

The mode and the tools allowed for the rest of the conversation are kept with the conversation
(`Session.permissions`), so they still hold when it is opened again.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Literal

from emerge.agent.middleware import AgentMiddleware, ToolHandler
from emerge.agent.state import TurnContext
from emerge.agent.tool import ToolResult, Toolset, error_result
from emerge.models.types import ToolCall

PermissionMode = Literal["ask", "full"]
PERMISSION_MODES: tuple[PermissionMode, ...] = ("ask", "full")
# The user's answer: run it this time; run this tool without asking for the rest of the conversation; do not run it.
Decision = Literal["once", "always", "deny"]

DECLINED = (
    "not executed: the user declined it. Do not run it again unless they ask; when what to do instead is "
    "unclear, ask them."
)
NOBODY_TO_ASK = (
    "not executed: in this conversation such a call waits for the user's approval, and nobody can be asked "
    "here: it runs without an interface."
)


@dataclass(frozen=True)
class ApprovalRequest:
    """A call waiting for the user: which tool, and what running it would do, in words for a person."""

    call_id: str
    tool: str
    text: str


# What the interface gives the main agent to ask the user with; it returns the user's answer.
Approver = Callable[[ApprovalRequest], Awaitable[Decision]]


class Approval(AgentMiddleware):
    """In the `ask` mode, holds back a call that needs approval until the user has answered.

    `approver` is read at every call, so an interface that attaches after the agent was made is asked as soon
    as it is there. `on_change(mode, allowed)` hears whenever the mode or the allowed tools change, to keep
    them; `on_event(**payload)` hears every question and answer, for the trace.
    """

    def __init__(
        self,
        tools: Toolset,
        *,
        mode: PermissionMode,
        allowed: Iterable[str] = (),
        approver: Callable[[], Approver | None],
        on_change: Callable[[PermissionMode, frozenset[str]], None],
        on_event: Callable[..., None],
    ) -> None:
        self.tools = tools
        self.mode: PermissionMode = mode
        self.allowed = frozenset(allowed)
        self._approver = approver
        self._on_change = on_change
        self._on_event = on_event

    def set_mode(self, mode: PermissionMode) -> None:
        if mode not in PERMISSION_MODES:
            raise ValueError(f"the permission mode is one of {list(PERMISSION_MODES)}, not {mode!r}")
        if mode != self.mode:
            self.mode = mode
            self._on_change(self.mode, self.allowed)

    async def wrap_tool_call(self, ctx: TurnContext, call: ToolCall, handler: ToolHandler) -> ToolResult:
        tool = self.tools.get(call.name)
        if self.mode == "full" or tool is None or call.name in self.allowed:
            return await handler(ctx, call)
        try:
            text = await tool.approval(call.arguments, ctx)
        except Exception as e:  # what the call would do is unknown, so it does not run unasked
            return error_result(call.name, f"not executed: could not tell what it would do ({type(e).__name__}: {e})")
        if text is None:
            return await handler(ctx, call)
        approver = self._approver()
        if approver is None:
            self._on_event(phase="unasked", call_id=call.id, tool=call.name, text=text)
            return error_result(call.name, NOBODY_TO_ASK)
        self._on_event(phase="asked", call_id=call.id, tool=call.name, text=text)
        decision = await approver(ApprovalRequest(call.id, call.name, text))
        self._on_event(phase="answered", call_id=call.id, tool=call.name, decision=decision)
        if decision == "deny":
            return error_result(call.name, DECLINED)
        if decision == "always":
            self.allowed = self.allowed | {call.name}
            self._on_change(self.mode, self.allowed)
        return await handler(ctx, call)
