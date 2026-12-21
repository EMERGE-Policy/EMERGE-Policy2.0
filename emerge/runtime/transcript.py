"""Transcripts: what an agent or a node did, in order, made from its events; and each node instance's
log, its transcript written to its folder.

A transcript is a list of entries: dicts with a `role`, and the `time` of the event that made them (None
for those rebuilt from a stored conversation). An event makes the same entries wherever a transcript is
kept, so the interface and a node's log cannot tell different stories.

    role                 what it is                                                made from
    thinking, assistant  a reply of the agent's model, whole: reasoning, text      agent.message (assistant)
    call, result         a tool call with its arguments; what the tool returned    tool.started, tool.finished
    compacted            its history was compacted: how, and the tokens saved      agent.compacted

`agent_entries` makes these. A node's transcript (`node_entries`) holds, besides, what the node took
part in:

    input                what its agent was told that is no message: its task,     agent.message (user)
                         a note on the nodes connected to it
    received             what reached it: a message from the main agent or from    node.message, node.answer
                         a node connected to it, an answer from the main agent
    sent                 what it sent: a message to a node connected to it, a      node.message_sent,
                         question or a report to the main agent                    node.ask, node.report
    log                  a log record of its process: what its code logged or      node.log
                         printed, a warning, a traceback
    state                it started, paused, resumed, was asked to stop, ended     node.state, node.stale
    event                an event it pushed itself (`ctx.emit_event`)              node.custom

`Transcript` keeps one live, for the interface: a reply streams in first, its model.token events growing
`streaming` entries, until its agent.message puts it in their place whole. `NodeLog` appends each node
instance's entries to the instance's node.log as their events come. `entry_heading` and `entry_body` are
how an entry reads, in the log and in the interface alike.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from emerge.callbacks import CallbackHandler
from emerge.events import Event, EventType
from emerge.graph.node import MAIN_AGENT_ID
from emerge.runtime.bus import NODE_STALE
from emerge.runtime.state import TERMINAL_STATES

# One entry of a transcript: a dict with a `role` and the `time` of the event that made it.
Entry = dict[str, Any]

# How each state of a node is marked wherever it is shown.
STATE_MARKS = {
    "pending": "○", "starting": "◔", "running": "●", "paused": "‖", "stopping": "◌",
    "finished": "✓", "failed": "✗", "stopped": "■", "skipped": "–",
}

# What a node's change of state is called in its transcript, by (previous state, state). Being asked to
# stop and ending are named whatever came before; other changes make no entry.
_CHANGES = {
    ("starting", "running"): "started",
    ("starting", "paused"): "started paused",
    ("running", "paused"): "paused",
    ("paused", "running"): "resumed",
}


# -- entries ------------------------------------------------------------------------------------


def reply_entries(text: str, reasoning: str, at: float | None) -> list[Entry]:
    """A reply of the agent's model, whole: its reasoning, then its text, each if there is any."""
    return [
        {"role": role, "text": value, "time": at}
        for role, value in (("thinking", reasoning), ("assistant", text))
        if value
    ]


def call_entry(call_id: str, tool: str, arguments: dict[str, Any], at: float | None) -> Entry:
    """A tool call, with the arguments the model gave it."""
    return {"role": "call", "call_id": call_id, "tool": tool, "arguments": arguments, "time": at}


def result_entry(call_id: str, tool: str, content: str, images: list[str], is_error: bool, at: float | None) -> Entry:
    """What a tool call returned: its text, and the paths of the images it handed the model."""
    return {
        "role": "result",
        "call_id": call_id,
        "tool": tool,
        "content": content,
        "images": images,
        "is_error": is_error,
        "time": at,
    }


def agent_entries(event: Event) -> list[Entry]:
    """The entries an event of an agent makes: a reply of its model, whole, its tool calls, and its compactions."""
    kind, payload = event.type, event.payload
    if kind == EventType.AGENT_MESSAGE and payload.get("role") == "assistant":
        return reply_entries(payload.get("text", ""), payload.get("reasoning", ""), event.timestamp)
    if kind == EventType.TOOL_STARTED:
        return [call_entry(payload["call_id"], payload["tool"], payload.get("arguments") or {}, event.timestamp)]
    if kind == EventType.AGENT_COMPACTED:
        how = (
            "cleared older tool results and images" if payload["how"] == "cleared"
            else "summarized what came before its last replies"
        )
        text = f"compacted: {how}, about {payload['freed']} of {payload['before']} tokens"
        return [{"role": "compacted", "text": text, "time": event.timestamp}]
    if kind == EventType.TOOL_FINISHED:
        return [
            result_entry(
                payload["call_id"],
                payload["tool"],
                payload.get("content", ""),
                payload.get("images", []),
                bool(payload.get("is_error")),
                event.timestamp,
            )
        ]
    return []


def node_entries(event: Event) -> list[Entry]:
    """The entries an event of a node makes in its transcript: its agent's, and what the node took part in."""
    kind, payload, at = event.type, event.payload, event.timestamp
    if kind == EventType.AGENT_MESSAGE and payload.get("role") == "user":
        return [{"role": "input", "text": payload.get("text", ""), "time": at}]
    if kind == EventType.NODE_MESSAGE:
        return [_exchange("received", payload["sender"], "message", payload, at)]
    if kind == EventType.NODE_MESSAGE_SENT:
        return [_exchange("sent", payload["to"], "message", payload, at)]
    if kind == EventType.NODE_ANSWER:
        return [_exchange("received", MAIN_AGENT_ID, "answer", {"text": payload.get("answer", "")}, at)]
    if kind == EventType.NODE_ASK:
        return [_exchange("sent", MAIN_AGENT_ID, "question", {"text": payload.get("question", "")}, at)]
    if kind == EventType.NODE_REPORT:
        return [_exchange("sent", MAIN_AGENT_ID, "report", payload, at)]
    if kind == EventType.NODE_LOG:
        return [{"role": "log", **{key: payload[key] for key in ("level", "logger", "message")}, "time": at}]
    if kind == EventType.NODE_STATE or (kind == NODE_STALE and payload.get("kind") == "state"):
        state = payload["state"]
        change = (
            "asked to stop" if state == "stopping"
            else state if state in TERMINAL_STATES
            else _CHANGES.get((payload.get("previous"), state))
        )
        if change is None:
            return []
        if change.startswith("started"):
            change += f" · {event.instance_id}"
        if kind == NODE_STALE:
            # The end of an instance replaced, or taken out of the graph before it started.
            change += f" · {event.instance_id} is no longer current"
        details = [payload.get(key) for key in ("outcome", "reason", "error")]
        return [{"role": "state", "state": state, "text": " · ".join([change, *filter(None, details)]), "time": at}]
    if kind == EventType.NODE_CUSTOM:
        return [{"role": "event", "payload": payload, "time": at}]
    return agent_entries(event)


def _exchange(role: str, peer: str, what: str, payload: dict[str, Any], at: float) -> Entry:
    """A message the node received from `peer`, or sent to it: text, data and refs as the payload has them."""
    return {
        "role": role,
        "peer": peer,
        "what": what,
        "text": payload.get("text", ""),
        "data": payload.get("data"),
        "refs": payload.get("refs", []),
        "tick": payload.get("tick"),
        "time": at,
    }


# -- how an entry reads -----------------------------------------------------------------------------


def entry_heading(entry: Entry) -> str:
    """The first line of an entry."""
    match entry["role"]:
        case "thinking":
            return "thinking"
        case "assistant":
            return "reply"
        case "call":
            return f"→ {entry['tool']} {json.dumps(entry['arguments'], ensure_ascii=False)}"
        case "result":
            return f"← {entry['tool']}" + (" · error" if entry["is_error"] else "")
        case "input":
            return "⇐ input"
        case "received":
            return f"⇐ {entry['peer']} · {entry['what']}" + _tick_suffix(entry)
        case "sent":
            return f"⇒ {entry['peer']} · {entry['what']}" + _tick_suffix(entry)
        case "log":
            level = "" if entry["level"] == "INFO" else f"{entry['level']} "
            first = entry["message"].partition("\n")[0]
            return f"{level}{entry['logger']}: {first}"
        case "state":
            return f"{STATE_MARKS[entry['state']]} {entry['text']}"
        case "compacted":
            return f"◇ {entry['text']}"
        case _:
            return "event"


def _tick_suffix(entry: Entry) -> str:
    return "" if entry.get("tick") is None else f" · tick {entry['tick']}"


def entry_body(entry: Entry) -> str:
    """The rest of an entry, whole: a reply, what a tool returned, a message, the further lines of a log record."""
    match entry["role"]:
        case "thinking" | "assistant" | "input":
            return entry["text"]
        case "result":
            lines = [entry["content"]] if entry["content"] else []
            return "\n".join([*lines, *(f"image: {path}" for path in entry["images"])])
        case "received" | "sent":
            lines = [entry["text"]] if entry["text"] else []
            if entry["data"] is not None:
                lines.append("data: " + json.dumps(entry["data"], ensure_ascii=False))
            lines += [f"ref: {ref['producer_instance']}/{ref['folder']}/{ref['key']}" for ref in entry["refs"]]
            return "\n".join(lines)
        case "log":
            return entry["message"].partition("\n")[2]
        case "event":
            return json.dumps(entry["payload"], ensure_ascii=False)
        case _:
            return ""


# -- kept live ----------------------------------------------------------------------------------


class Transcript:
    """One agent's or node's transcript, kept live: the entries `entries_of` makes of its events, and the
    reply its model is streaming in until that reply comes whole."""

    def __init__(self, speaker: str, entries_of: Callable[[Event], list[Entry]] = agent_entries) -> None:
        # Who speaks in it, shown above its replies.
        self.speaker = speaker
        self.entries: list[Entry] = []
        # Token totals of its model calls, side requests included.
        self.usage = {"input": 0, "output": 0, "total": 0, "cached": 0}
        # The result of each tool call, by call id: a call is shown together with it.
        self.results: dict[str, Entry] = {}
        self._entries_of = entries_of
        # The reply streaming in, by role (thinking, assistant).
        self._streaming: dict[str, Entry] = {}

    def accept(self, event: Event) -> bool:
        """Take one event; False when it changes nothing."""
        kind, payload = event.type, event.payload
        if kind == EventType.MODEL_USAGE:
            usage = payload.get("usage", {})
            self.usage["input"] += usage.get("input_tokens", 0)
            self.usage["output"] += usage.get("output_tokens", 0)
            self.usage["total"] += usage.get("total_tokens", 0)
            self.usage["cached"] += usage.get("cached_tokens") or 0
            return True
        # The tokens of a side request (a node's question, compaction) are not a reply of this agent.
        if kind == EventType.MODEL_TOKEN and payload.get("side") is None:
            role = "thinking" if payload.get("kind") == "reasoning" else "assistant"
            entry = self._streaming.get(role)
            if entry is None:
                entry = self._streaming[role] = {"role": role, "text": "", "streaming": True, "time": event.timestamp}
                self.entries.append(entry)
            entry["text"] += payload.get("text", "")
            return True
        if kind == EventType.MODEL_FINISHED and payload.get("side") is None and payload.get("error"):
            # A reply cut off never reached the conversation.
            self.drop_stream()
            return True
        entries = self._entries_of(event)
        if kind == EventType.AGENT_MESSAGE and payload.get("role") == "assistant":
            # The reply, whole, takes the place of what streamed in of it.
            streaming, self._streaming = self._streaming, {}
            for entry in entries:
                live = streaming.pop(entry["role"], None)
                if live is None:
                    self.entries.append(entry)
                else:
                    self.entries[self.entries.index(live)] = entry
            for live in streaming.values():
                self.entries.remove(live)
            return True
        self.extend(entries)
        return bool(entries)

    def extend(self, entries: list[Entry]) -> None:
        """Append entries, e.g. ones rebuilt from a stored conversation."""
        self.entries.extend(entries)
        self.results.update((entry["call_id"], entry) for entry in entries if entry["role"] == "result")

    def drop_stream(self) -> None:
        """Take out the reply still streaming in: it will not come whole (the turn or the node ended)."""
        for entry in self._streaming.values():
            self.entries.remove(entry)
        self._streaming.clear()


# -- written to the node's folder ---------------------------------------------------------------


class NodeLog(CallbackHandler):
    """Appends each node instance's transcript to its log, the file `path_of(run_id, node_id, instance_id)`:
    an entry at a time as its events come, so the file can be followed while the node runs.

    An entry reads as its time and heading on one line and its body below, indented, whole: what the
    interface cuts short, the log keeps.
    """

    def __init__(self, path_of: Callable[[str, str, str], Path]) -> None:
        self.path_of = path_of

    def accepts(self, event: Event) -> bool:
        # A reply comes whole in its agent.message; the tokens it streamed in add nothing.
        return event.instance_id is not None and event.type != EventType.MODEL_TOKEN

    async def on_event(self, event: Event) -> None:
        lines: list[str] = []
        for entry in node_entries(event):
            lines.append(f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(entry['time']))}  {entry_heading(entry)}")
            lines.extend("    " + line for line in entry_body(entry).splitlines())
        if lines:
            assert event.run_id is not None and event.node_id is not None and event.instance_id is not None
            path = self.path_of(event.run_id, event.node_id, event.instance_id)
            await asyncio.to_thread(self._write, path, "\n".join(lines) + "\n")

    def _write(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as file:
            file.write(text)
