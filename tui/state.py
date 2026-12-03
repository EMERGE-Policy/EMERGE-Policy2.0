"""What the screen shows, reduced from events: the transcripts and the sidebar's run picture.

`ViewState.accept(event)` takes every event the TUI's callback handler sees, `replay` the events of a run's
trace written before the screen opened, and `accept_values` the snapshots of a `values` stream subscription.
Nothing here draws; app.py renders the state.

There is a transcript for the main agent, and one for every node, by run and node: an event that names a
node goes to that node's transcript, any other event to the main agent's. Their entries are made the way
the node's log makes them (emerge/runtime/transcript.py): replies with their thinking, tool calls and
their results, and in a node's what it received and sent, its log records and its changes of state, every
instance of the node one after the other. The main agent's also shows every node of the current run
starting and ending, a line each.

The main agent's transcript holds entries of the interface's own besides, dicts with a `role`:

- `user`: what the user typed (shown at once, `queued` until it reaches the main agent);
- `notice`: a run notification or a control record that reached the main agent;
- `fork`: a node's question, answered on the side, then the answer;
- `node`: a node starting or ending, with its outcome, reason or error;
- `system`: notes from the interface itself.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from emerge.events import Event, EventType
from emerge.agent.context import SUMMARY_PREFIX
from emerge.models.types import Message, TextPart
from emerge.runtime import NODE_STALE, Transcript, call_entry, node_entries, reply_entries, result_entry

# Event names of the main agent and the run (module constants there, not in EventType).
AGENT_TURN = "agent.turn"
AGENT_INBOX = "agent.inbox"
AGENT_FORK = "agent.fork"
AGENT_CONTROL = "agent.control"
RUN_STATUS = "run.status"
RUN_IDLE = "run.idle"

ENDED = frozenset({"finished", "failed", "stopped", "skipped"})
# Lines of the conversation that are framework input, not the user speaking.
_NOTICE_PREFIXES = ("[Run notifications", "[Control channel]")
_HIDDEN_PREFIXES = ("[Run status",)


@dataclass
class ViewState:
    workspace: str = ""
    model: str = ""
    session_id: str = ""
    session_title: str = ""
    agent_status: str = "starting"
    main: Transcript = field(default_factory=lambda: Transcript("EMERGE"))
    # Every node's transcript, by run and node.
    node_transcripts: dict[tuple[str, str], Transcript] = field(default_factory=dict)
    turn_started: float | None = None
    turn_seconds: float = 0.0
    # The current run, as the last values snapshot and run events show it.
    run_id: str | None = None
    run_status: str = ""
    graph_version: int = 0
    nodes: dict[str, dict[str, Any]] = field(default_factory=dict)
    node_types: dict[str, str] = field(default_factory=dict)
    asks: dict[str, tuple[str, str]] = field(default_factory=dict)
    recent: deque[str] = field(default_factory=lambda: deque(maxlen=8))
    dirty: bool = True
    _queued: deque[dict[str, Any]] = field(default_factory=deque)
    # The main agent's answers on the side, still waiting to be given.
    _forks: dict[str, dict[str, Any]] = field(default_factory=dict)

    # -- what the interface itself adds ------------------------------------------------------

    def note(self, text: str, kind: str = "") -> None:
        """A line the interface adds to the main agent's transcript; `kind` (session, robot, services, warn, error)
        picks its highlight."""
        self.main.entries.append({"role": "system", "text": text, "kind": kind})
        self.dirty = True

    def user_typed(self, text: str) -> None:
        entry = {"role": "user", "text": text, "queued": True}
        self.main.entries.append(entry)
        self._queued.append(entry)
        self.dirty = True

    def reset(self, session_id: str, title: str = "") -> None:
        """A different session: start the transcripts and the run picture over."""
        self.session_id, self.session_title = session_id, title
        self.main = Transcript("EMERGE")
        self.node_transcripts.clear()
        self._queued.clear()
        self._forks.clear()
        self.run_id, self.run_status, self.graph_version = None, "", 0
        self.nodes.clear()
        self.node_types.clear()
        self.asks.clear()
        self.recent.clear()
        self.turn_started, self.turn_seconds = None, 0.0
        self.dirty = True

    def load_history(self, messages: list[Message]) -> None:
        """The stored conversation of a session being opened, as the main transcript's entries."""
        entries = self.main.entries
        # The tool each call went to, by call id.
        tools: dict[str, str] = {}
        for message in messages:
            text = message.text
            if message.role == "user":
                parts = [part.text for part in message.content if isinstance(part, TextPart)]
                if not text or text.startswith(_HIDDEN_PREFIXES):
                    continue
                if text.startswith("[Session reopened]"):
                    entries.append({"role": "system", "text": text})
                elif text.startswith(_NOTICE_PREFIXES):
                    entries.append({"role": "notice", "text": text})
                elif any(part.startswith(SUMMARY_PREFIX) for part in parts):
                    # A summary's first part is the conversation's opening, kept word for word.
                    entries.append({"role": "user", "text": parts[0]})
                    entries.append({"role": "system", "text": "(earlier conversation compacted)"})
                else:
                    entries.append({"role": "user", "text": text})
            elif message.role == "assistant":
                self.main.extend(reply_entries(text, message.reasoning, None))
                for call in message.tool_calls:
                    tools[call.id] = call.name
                    self.main.extend([call_entry(call.id, call.name, call.arguments, None)])
            elif message.role == "tool" and message.tool_call_id in tools:
                images = [image.path for image in message.images]
                is_error = text.startswith('{"tool"')
                self.main.extend([result_entry(message.tool_call_id, tools[message.tool_call_id], text, images, is_error, None)])
        self.dirty = True

    def replay(self, events: Iterable[Event]) -> None:
        """Events a run's trace holds from before the screen opened, into its nodes' transcripts."""
        for event in events:
            if event.node_id is not None:
                self._node_event(event)
        self.dirty = True

    def node_transcript(self, run_id: str, node_id: str) -> Transcript:
        """The transcript of a node of a run; empty until something of the node comes."""
        key = (run_id, node_id)
        if key not in self.node_transcripts:
            self.node_transcripts[key] = Transcript(node_id, node_entries)
        return self.node_transcripts[key]

    # -- events ---------------------------------------------------------------------------------

    def accept(self, event: Event) -> None:
        if event.node_id is None:
            handled = self._main_event(event)
        else:
            handled = self._node_event(event)
            if event.type == EventType.NODE_STATE and event.run_id == self.run_id:
                self._node_state(event)
            elif event.type == EventType.NODE_ASK:
                self.asks[str(event.payload.get("ask_id"))] = (event.node_id, str(event.payload.get("question", "")))
            elif event.type == EventType.NODE_ANSWER:
                self.asks.pop(str(event.payload.get("ask_id")), None)
        if handled:
            self.dirty = True

    def accept_values(self, run_id: str, payload: dict[str, Any]) -> None:
        """A `values` snapshot of the current run: topology and node states."""
        if run_id != self.run_id:
            return
        self.graph_version = int(payload.get("graph_version", self.graph_version))
        graph = payload.get("graph", {}).get("nodes", {})
        self.node_types = {node_id: spec.get("type", "") for node_id, spec in graph.items()}
        self.nodes = {node_id: dict(view) for node_id, view in payload.get("nodes", {}).items()}
        self.dirty = True

    # -- details --------------------------------------------------------------------------------

    def _main_event(self, event: Event) -> bool:
        """An event of the main agent or of the run as a whole; False when the screen shows nothing of it."""
        kind, payload = event.type, event.payload
        if self.main.accept(event):
            return True
        if kind == EventType.MODEL_STARTED:
            if payload.get("side") == "compaction":
                self.note("compacting the conversation…")
        elif kind == EventType.AGENT_MESSAGE:
            text = str(payload.get("text", ""))
            if text.startswith("[Session reopened]"):
                self.main.entries.append({"role": "system", "text": text})
        elif kind == AGENT_INBOX:
            self._inbox(payload)
        elif kind == AGENT_TURN:
            self._turn(payload)
        elif kind == AGENT_FORK:
            self._fork(payload)
        elif kind == AGENT_CONTROL:
            self.note(f"control: {payload.get('text')}")
        elif kind == RUN_STATUS and event.run_id == self.run_id:
            self.run_status = str(payload.get("status"))
        elif kind == RUN_IDLE and event.run_id == self.run_id:
            self.recent.append("graph idle: every node has ended")
        elif kind == EventType.RUN_FINISHED and event.run_id == self.run_id:
            self.run_status = str(payload.get("status"))
            self.recent.append(f"run ended: {payload.get('status')}")
        elif kind == EventType.GRAPH_PATCHED and event.run_id == self.run_id:
            self.graph_version = int(payload.get("version", self.graph_version))
            self.recent.append(f"graph v{payload.get('previous_version')} → v{payload.get('version')}")
        else:
            return False
        return True

    def _node_event(self, event: Event) -> bool:
        """An event of a node, into its transcript; False when the transcript shows nothing of it."""
        transcript = self.node_transcript(str(event.run_id), str(event.node_id))
        if event.type in (EventType.NODE_STATE, NODE_STALE) and event.payload.get("state") in ENDED:
            # A reply still streaming in when the instance ended (a replaced one too) never came whole.
            transcript.drop_stream()
        return transcript.accept(event)

    def _inbox(self, payload: dict[str, Any]) -> None:
        kind, text = payload.get("kind"), str(payload.get("text", ""))
        if kind == "user":
            entry = self._queued.popleft() if self._queued else None
            if entry is None:
                # Typed elsewhere (another interface, a queued message after reopening).
                self.main.entries.append({"role": "user", "text": text})
            else:
                entry["queued"] = False
        else:
            self.main.entries.append({"role": "notice", "kind": kind, "text": text})

    def _turn(self, payload: dict[str, Any]) -> None:
        if payload.get("phase") == "started":
            self.agent_status = "working"
            self.turn_started = time.monotonic()
            return
        self.agent_status = "sleeping"
        reason = payload.get("finish_reason")
        # A reply still streaming in when the turn ended (interrupted, closed) never came whole.
        self.main.drop_stream()
        if self.turn_started is not None:
            self.turn_seconds = time.monotonic() - self.turn_started
            self.turn_started = None
        if payload.get("error"):
            self.note(f"the turn failed: {payload['error']}")
        elif reason == "cancelled":
            self.note("the turn was interrupted and dropped")
        elif reason not in ("stop", "closed"):
            self.note(f"the turn ended: {reason}")

    def _fork(self, payload: dict[str, Any]) -> None:
        ask_id = str(payload.get("ask_id"))
        if payload.get("phase") == "started":
            entry = {"role": "fork", "node": payload.get("node_id"), "question": payload.get("question", ""), "answer": None}
            self._forks[ask_id] = entry
            self.main.entries.append(entry)
        else:
            entry = self._forks.pop(ask_id, None)
            if entry is not None:
                entry["answer"] = payload.get("answer", "")

    def _node_state(self, event: Event) -> None:
        """A node of the current run changed state: the sidebar, and its start or end in the main transcript."""
        payload = event.payload
        node = self.nodes.setdefault(str(event.node_id), {})
        state = str(payload.get("state"))
        node.update(state=state, outcome=payload.get("outcome"), reason=payload.get("reason") or "", error=payload.get("error"))
        line = _node_line(str(event.node_id), payload)
        if line is not None:
            self.main.entries.append(line)
        if state in ENDED:
            detail = payload.get("outcome") or payload.get("error") or ""
            self.recent.append(f"{event.node_id} {state}{': ' + str(detail)[:60] if detail else ''}")


def _node_line(node_id: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    """The entry of a node starting or ending, from its node.state payload; None for any other change."""
    state = payload.get("state")
    if state not in ENDED and not (state == "running" and payload.get("previous") == "starting"):
        return None
    return {
        "role": "node",
        "node": node_id,
        "state": state,
        "outcome": payload.get("outcome"),
        "reason": payload.get("reason") or "",
        "error": payload.get("error"),
    }
