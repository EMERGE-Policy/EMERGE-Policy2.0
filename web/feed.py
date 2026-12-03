"""What one browser tab is sent: every conversation of the workspace in the list, and every open one whole (its
state, its graph, its robot and its main agent's transcript), each only when it changed, so the tab holds all of
them live and going from one to another is immediate; and the transcript of the one node the tab looks at.

A `Feed` is one tab's WebSocket. The tab says which conversation is on its screen and which node's transcript it
looks at (`watch`); the feed sends JSON messages with a `type`:

    hello           the workspace, the most conversations open at once, the server's clock
    sessions        every conversation of the workspace, the open ones with how they stand
    services        how each model service stands
    conversation    an open conversation's state: main agent, run, simulation, approvals, node questions
    catalog         its node types
    graph           its current run's graph (`graph_section`)
    robot           its robot (web/robot_view.py): twice a second for the one on screen, the others every few
    transcript      its main agent's transcript, or the watched node's, as changes (below)
    gone            it is no longer open: the tab drops what it has of it
    pulse           a message crossing the graph on screen, or something that wants the user (`alert`)

Every message about a conversation carries its `epoch` (web/hub.py): a conversation closed and opened again is a
new one, and a tab seeing a new epoch starts it over. A transcript is sent as its entries' keys in order, with only
the entries the tab does not have yet or that changed since; entries are what emerge/runtime/transcript.py and
tui/state.py make, with a tool call carrying its result, and with `heading` and `body` as
emerge/runtime/transcript.py reads them, so the browser says what the TUI and node.log say.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any, Protocol

from fastapi import WebSocket

from emerge.runtime import Transcript, entry_body, entry_heading
from emerge.storage.artifacts import node_dir
from tui.state import ViewState
from web.hub import MAX_OPEN, Conversation, EntryKeys, Hub, NodeTracker

# Entries whose wording comes from emerge/runtime/transcript.py, as a heading and a body.
_READ_ROLES = frozenset({"input", "received", "sent", "log", "state", "compacted", "event"})
# The shortest time between two rounds of changes: streamed tokens come far faster than a screen needs them.
_FLUSH_INTERVAL = 0.06
# How often the robot of the conversation on screen is sent, and of the others.
_ROBOT_INTERVAL = 0.5
_ROBOT_BACKGROUND = 3.0
# What a tab is sent of each open conversation besides transcripts, each kept apart.
_SECTIONS = ("conversation", "catalog", "graph", "robot")


class Picture(Protocol):
    """A conversation as the graph section reads it: an open one (`Conversation`), or one looked at while it is
    not open (`History`)."""

    view: ViewState
    tracker: NodeTracker
    values: dict[str, Any] | None
    draft: dict[str, Any] | None

    @property
    def folder(self) -> Path: ...


class TranscriptFeed:
    """What a tab has of one transcript, to send it only what changed."""

    def __init__(self) -> None:
        self.order: list[int] = []
        self.sent: dict[int, str] = {}
        # Entries that can no longer change, by key: not looked at again.
        self.settled: set[int] = set()

    def changes(self, transcript: Transcript, keys: EntryKeys) -> dict[str, Any] | None:
        """The keys in order and the entries the tab lacks; None when it has everything."""
        order: list[int] = []
        changed: dict[int, dict[str, Any]] = {}
        for entry in transcript.entries:
            # A tool's result is shown with its call.
            if entry["role"] == "result":
                continue
            key = keys.of(entry)
            order.append(key)
            if key in self.settled:
                continue
            shown = {**entry, "key": key}
            if entry["role"] == "call":
                shown["result"] = transcript.results.get(entry["call_id"])
            if entry["role"] in _READ_ROLES:
                shown.update(heading=entry_heading(entry), body=entry_body(entry))
            text = json.dumps(shown, ensure_ascii=False, default=str)
            if self.sent.get(key) != text:
                self.sent[key] = text
                changed[key] = shown
            # One that cannot change any more is not looked at again.
            if not (
                shown.get("streaming")
                or (entry["role"] == "call" and shown["result"] is None)
                or (entry["role"] == "user" and shown.get("queued"))
                or (entry["role"] == "fork" and shown.get("answer") is None)
            ):
                self.settled.add(key)
        if order == self.order and not changed:
            return None
        self.order = order
        return {"order": order, "entries": changed}


class Feed:
    """One browser tab: what it looks at, and what it has been sent."""

    def __init__(self, hub: Hub, socket: WebSocket) -> None:
        self.hub = hub
        self.socket = socket
        # The conversation on the tab's screen: its robot is sent more often, and the messages crossing its graph.
        self.focus: str | None = None
        # The node whose transcript the tab looks at, as (session_id, run_id, node_id).
        self.node: tuple[str, str, str] | None = None
        self._woken = asyncio.Event()
        self._pulses: list[dict[str, Any]] = []
        # The JSON last sent of each section, by "<section>:<session_id>" (and "sessions", "services").
        self._sent: dict[str, str] = {}
        # Each open conversation's (epoch, revision) as last sent.
        self._seen: dict[str, tuple[int, int]] = {}
        self._main: dict[str, TranscriptFeed] = {}
        self._robot_at: dict[str, float] = {}
        self._node = TranscriptFeed()
        self._node_seen: tuple[int, int] | None = None

    # -- the hub's side (Listener) -----------------------------------------------------------------------

    def wake(self) -> None:
        self._woken.set()

    def pulse(self, session_id: str, pulse: dict[str, Any]) -> None:
        # Alerts go to every tab; a message crossing a graph only to the tab showing it.
        if "alert" in pulse or session_id == self.focus:
            self._pulses.append({"session_id": session_id, **pulse})
            self._woken.set()

    # -- the tab's side ----------------------------------------------------------------------------------

    def watch(self, focus: str | None, node: tuple[str, str, str] | None) -> None:
        """Put another conversation on screen, or look at another node's transcript: that one starts over."""
        self.focus = focus
        if node != self.node:
            self.node = node
            self._node, self._node_seen = TranscriptFeed(), None
        self._woken.set()

    async def run(self) -> None:
        """Send what changed, round after round, until the tab goes away."""
        hello = {"type": "hello", "workspace": self.hub.workspace.name, "limit": MAX_OPEN, "server_time": time.time()}
        await self._send(hello)
        while True:
            try:
                await asyncio.wait_for(self._woken.wait(), _ROBOT_INTERVAL)
            except TimeoutError:
                pass
            self._woken.clear()
            await self._flush()
            await asyncio.sleep(_FLUSH_INTERVAL)

    async def _flush(self) -> None:
        hub = self.hub
        sessions = {"type": "sessions", "sessions": self._sessions(), "open": len(hub.conversations) + len(hub.opening)}
        await self._section("sessions", sessions)
        await self._section("services", {"type": "services", "services": hub.services})
        pulses, self._pulses = self._pulses, []
        for pulse in pulses:
            await self._send({"type": "pulse", **pulse})
        open_now = {c.session_id: c for c in hub.conversations.values() if c.session_id is not None}
        for session_id in [session_id for session_id in self._seen if session_id not in open_now]:
            self._forget(session_id)
            await self._send({"type": "gone", "session_id": session_id})
        for session_id, conversation in open_now.items():
            await self._conversation(session_id, conversation)
        if self.node is not None and (conversation := open_now.get(self.node[0])) is not None:
            seen = (conversation.epoch, conversation.revision)
            if self._node_seen is None or self._node_seen[0] != conversation.epoch:
                self._node = TranscriptFeed()
            if seen != self._node_seen:
                self._node_seen = seen
                session_id, run_id, node_id = self.node
                changes = self._node.changes(conversation.view.node_transcript(run_id, node_id), conversation.keys)
                if changes is not None:
                    where = {"session_id": session_id, "epoch": conversation.epoch, "run_id": run_id, "node_id": node_id}
                    await self._send({"type": "transcript", "target": "node", **where, **changes})

    async def _conversation(self, session_id: str, conversation: Conversation) -> None:
        """What changed of one open conversation since the tab was last sent it."""
        seen = self._seen.get(session_id)
        if seen is None or seen[0] != conversation.epoch:
            self._forget(session_id)
            self._main[session_id] = TranscriptFeed()
        tag = {"session_id": session_id, "epoch": conversation.epoch}
        if seen != (conversation.epoch, conversation.revision):
            self._seen[session_id] = (conversation.epoch, conversation.revision)
            await self._section(f"conversation:{session_id}", {"type": "conversation", **tag, **_state(conversation)})
            await self._section(f"catalog:{session_id}", {"type": "catalog", **tag, "catalog": conversation.catalog})
            await self._section(f"graph:{session_id}", {"type": "graph", **tag, **graph_section(conversation)})
            changes = self._main[session_id].changes(conversation.view.main, conversation.keys)
            if changes is not None:
                await self._send({"type": "transcript", "target": "main", **tag, **changes})
        interval = _ROBOT_INTERVAL if session_id == self.focus else _ROBOT_BACKGROUND
        if time.monotonic() - self._robot_at.get(session_id, 0.0) >= interval:
            self._robot_at[session_id] = time.monotonic()
            robot = await asyncio.to_thread(conversation.robot)
            await self._section(f"robot:{session_id}", {"type": "robot", **tag, "robot": robot})

    def _forget(self, session_id: str) -> None:
        """Drop what the tab was sent of a conversation: it closed, or it is another one now."""
        self._seen.pop(session_id, None)
        self._main.pop(session_id, None)
        self._robot_at.pop(session_id, None)
        for section in _SECTIONS:
            self._sent.pop(f"{section}:{session_id}", None)

    async def _section(self, key: str, message: dict[str, Any]) -> None:
        text = json.dumps(message, ensure_ascii=False, default=str, sort_keys=True)
        if self._sent.get(key) != text:
            self._sent[key] = text
            await self.socket.send_text(text)

    async def _send(self, message: dict[str, Any]) -> None:
        await self.socket.send_text(json.dumps(message, ensure_ascii=False, default=str))

    def _sessions(self) -> list[dict[str, Any]]:
        """Every conversation, those opening first, the open ones with how they stand."""
        hub = self.hub
        listed = []
        for record in hub.sessions:
            conversation = hub.conversations.get(record["session_id"])
            entry = {**record, "open": conversation is not None, "error": hub.errors.get(record["session_id"])}
            if conversation is not None:
                # Asked since the list was last read: the list has it once it is read again.
                entries = conversation.view.main.entries
                asked = entry.get("request") or next((item["text"] for item in entries if item.get("role") == "user"), None)
                entry.update(
                    title=conversation.title,
                    request=asked,
                    phase=conversation.phase,
                    agent_status=conversation.status.get("agent_status"),
                    run=conversation.status.get("run"),
                    simulation=conversation.status.get("simulation"),
                    approvals=len(conversation.approvals),
                    questions=len(conversation.view.asks),
                    running=sum(1 for node in conversation.view.nodes.values() if node.get("state") == "running"),
                )
            listed.append(entry)
        listed_ids = {record["session_id"] for record in hub.sessions}
        now = time.time()
        opening = [
            {
                "session_id": conversation.session_id,
                "title": "",
                "open": True,
                "phase": "opening",
                "launch": None if (launch := conversation.launch) is None else {"driver": launch.driver, "config": launch.config},
                "created_at": now,
                "updated_at": now,
            }
            for conversation in hub.opening
            if conversation.session_id not in listed_ids
        ]
        return opening + listed


def _state(conversation: Conversation) -> dict[str, Any]:
    """What the header, the conversation panel and the composer show besides the transcript."""
    view = conversation.view
    return {
        "title": conversation.title,
        "model": conversation.model,
        "phase": conversation.phase,
        "status": conversation.status,
        "turn_started_at": conversation.turn_started_at,
        "approvals": conversation.approvals,
        "questions": [
            {"ask_id": ask_id, "node_id": node_id, "question": question} for ask_id, (node_id, question) in view.asks.items()
        ],
        "usage": view.main.usage,
        "log": conversation.log_path.relative_to(conversation.hub.workspace).as_posix(),
    }


def graph_section(picture: Picture) -> dict[str, Any]:
    """The current run's graph and what the graph and its timeline show of it (`NodeTracker`): its commits, the
    messages between its nodes, each node's activity; with the folder of each node's current instance (its node.log
    and what it made), relative to the conversation's folder."""
    view = picture.view
    run_id = view.run_id
    usage = {node_id: transcript.usage for (run, node_id), transcript in view.node_transcripts.items() if run == run_id}
    folders = {}
    if run_id is not None and picture.values is not None:
        folder = picture.folder
        folders = {
            node_id: node_dir(folder, run_id, node_id, node["instance_id"]).relative_to(folder).as_posix()
            for node_id, node in picture.values["nodes"].items()
            if node["instance_id"]
        }
    return {
        "run_id": run_id,
        "run_status": view.run_status,
        "run_started_at": picture.tracker.started_at,
        "turns": picture.tracker.turns,
        "commits": picture.tracker.commits,
        "messages": picture.tracker.messages,
        "values": picture.values,
        "nodes": picture.tracker.nodes,
        "usage": usage,
        "folders": folders,
        "draft": picture.draft,
    }
