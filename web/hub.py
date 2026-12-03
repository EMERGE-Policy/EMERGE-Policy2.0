"""The conversations the web front end has open, at most `MAX_OPEN`, each in a worker process (web/worker.py),
and what each one has reported.

For every open conversation the hub keeps what a screen of it needs:

    view        a `ViewState` (tui/state.py): the main agent's and every node's transcript and the run picture,
                reduced from events exactly as the TUI reduces them
    status      the worker's last `status` report: the main agent, the current run, the simulation
    values      the current run's latest `values` snapshot: its graph and every node's state
    draft       the run's graph file when the main agent has edits not committed, with their diff
    approvals   the calls waiting for the user's approval
    tracker     what the graph and its timeline show of the current run besides node states (`NodeTracker`)

Every change bumps the conversation's `revision`; its `epoch` tells it from the same conversation closed and opened
again. Browsers read all of it through web/feed.py; the hub only wakes their feeds (`Listener`) when something
changed, and hands them each message that crosses the graph as it happens, to show it travelling.

A conversation that is not open is looked at without a worker (`history`): its traces hold every event it had, which
a fresh `ViewState` reduces as it would live, and its files hold its graph and its robot. Nothing is written.

    open        opens a stored conversation in a new worker; refused at `MAX_OPEN` open conversations, and while
                another process (a TUI, say) has the conversation's database open
    new         opens a new conversation, with the robot chosen in the browser
    close       the worker closes its conversation the way the TUI quits, and exits
    delete      removes a conversation open nowhere, with its whole folder

The TUI and the browser can serve the same workspace at once, but not the same conversation: `open` refuses a
conversation another process has open, and a conversation the browser has open should not be opened in a TUI.
The model services are the workspace's: the hub starts them as the TUI does, uses those already running, and
stops only those it started.
"""

from __future__ import annotations

import asyncio
import heapq
import itertools
import json
import logging
import os
import socket
import sys
import time
import uuid
from collections.abc import Coroutine
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

import psutil

from emerge.agent import AGENT_TURN
from emerge.agent.session import delete_session
from emerge.config import api_key_missing, init_workspace, load_config
from emerge.events import Event, EventType
from emerge.exceptions import EmergeError
from emerge.graph.node import MAIN_AGENT_ID
from emerge.graph.registry import NodeLocator, NodeRegistry
from emerge.models.types import Message
from emerge.nodes import NODE_TYPES
from emerge.storage.artifacts import graph_file, session_dir, sessions_dir, state_db_path, trace_file
from emerge.storage.base import read_session
from model_services import ModelServices
from robot import Launch, body_names, read_launch
from tui.state import ENDED, ViewState
from web.protocol import LINE_LIMIT, Command, Op, Report, line, parse_from_worker
from web.robot_view import robot_view

logger = logging.getLogger(__name__)

# The most conversations open at once: each has a worker, its node processes and usually a simulator.
MAX_OPEN = 10
# The workspace's folder for the hub's own files: each worker's output, `<session_id>.log`.
WEB_DIR = "web"
# The workspace's folder for the model services' output, one log a service (as the TUI has it).
MODEL_SERVICES_DIR = "model_services"
# The repository: workers run `python -m web.worker` from it.
_REPOSITORY = Path(__file__).resolve().parents[1]
# How long a worker may take to close its conversation (the application, then the simulation) before it is ended.
_CLOSE_TIMEOUT = 180.0
# How long a robot view stays fresh: browsers watching one conversation share it.
_ROBOT_VIEW_AGE = 0.4
# How often the list of conversations is read again, for those made or changed by a TUI.
_SESSIONS_INTERVAL = 15.0
# How many conversations that are not open are kept made (`Hub.history`), the latest looked at.
_HISTORIES = 4
# Each conversation the hub opens gets the next: one closed and opened again is told from what it was.
_EPOCHS = itertools.count(1)


def _builtin_catalog() -> list[dict[str, Any]]:
    """The node types every conversation has (emerge/nodes), as a conversation's catalog lists them: a conversation
    that is not open is read with these; the types written in it are known once it is opened."""
    registry = NodeRegistry()
    for cls in NODE_TYPES:
        registry.register(cls, NodeLocator(origin="module", module=cls.__module__))
    return [entry.to_dict() for entry in registry.catalog()]


def _read_trace(path: Path) -> list[Event]:
    """Every event of a trace, in the order they arrived; none for a trace not written."""
    if not path.is_file():
        return []
    return [Event.from_dict(json.loads(text)) for text in path.read_text(encoding="utf-8").splitlines()]


class ConversationError(EmergeError):
    """A conversation cannot do what was asked; the message says why."""


class Listener(Protocol):
    """A browser's feed, as the hub reaches it."""

    def wake(self) -> None:
        """Something changed; look again."""

    def pulse(self, session_id: str, pulse: dict[str, Any]) -> None:
        """A message crossed the graph of `session_id`: {"from", "to", "what", "time"}."""


class EntryKeys:
    """A stable key for every entry of a conversation's transcripts, for browsers to be sent only what changed
    (web/feed.py). Entries are dicts changed in place (a reply streaming in, a call getting its result), so they
    are known by identity; the map holds each entry, so an identity is not reused while the conversation is open."""

    def __init__(self) -> None:
        self._keys: dict[int, tuple[dict[str, Any], int]] = {}

    def of(self, entry: dict[str, Any]) -> int:
        known = self._keys.get(id(entry))
        if known is None or known[0] is not entry:
            known = self._keys[id(entry)] = (entry, len(self._keys) + 1)
        return known[1]


class NodeTracker:
    """What the graph and its timeline show of one run besides node states, from the conversation's events:

        started_at      when the run started
        turns           the main agent's turns in it, [start, end], end None while one goes on
        commits         each version of its graph, as committed: {"version", "time", "said"}, `said` being the last
                        thing the main agent said before the commit (what it meant the stage to do), or None
        messages        each message a node sent another, as it was handed over: [time, sender, receiver, refs], the
                        refs as the message carries them ({"producer", "producer_instance", "folder", "key"})
        nodes           each node, by id:

            instance_id     the instance the rest is about; a new one (the node replaced) starts with nothing
            started_at      when it started running; None before
            ended_at        when it ended; None before
            doing           what it is doing now: {"kind": "model", "since"} while its model answers, {"kind":
                            "tool", "tool", "arguments" (one line, cut short), "since"} while a tool runs; None between
            last            the tool it called last: {"tool", "is_error", "time"}
            waiting         messages sent to it before it started, kept for it until it does (runtime/bus.py)
            instances       every instance it had, oldest first: {"instance_id", "started_at", "ended_at", "state",
                            "outcome"}
    """

    def __init__(self, run_id: str | None, started_at: float | None = None, said: str | None = None) -> None:
        self.run_id = run_id
        self.started_at = started_at
        self.turns: list[list[float | None]] = []
        self.commits: list[dict[str, Any]] = []
        self.messages: list[list[Any]] = []
        self.nodes: dict[str, dict[str, Any]] = {}
        # What the main agent said last, before the run or in it: the next commit's `said`. A run's tracker starts
        # with what the main agent said before the run began.
        self.said = said

    def accept(self, event: Event) -> None:
        """Take an event of the conversation: what the main agent says whatever the run, the rest only of this run,
        of one of its nodes, of the main agent or of the run itself."""
        kind, payload = event.type, event.payload
        if kind == EventType.AGENT_MESSAGE and event.node_id is None:
            text = str(payload.get("text") or "").strip()
            if payload.get("role") == "assistant" and text:
                self.said = text
            return
        if event.run_id != self.run_id:
            return
        if event.node_id is None:
            if kind == EventType.RUN_STARTED:
                self.started_at = event.timestamp
            elif kind == EventType.GRAPH_PATCHED:
                self.commits.append({"version": payload.get("version"), "time": event.timestamp, "said": self.said})
                self.said = None
            elif kind == AGENT_TURN and payload.get("phase") == "started":
                self.turns.append([event.timestamp, None])
            elif kind == AGENT_TURN and self.turns and self.turns[-1][1] is None:
                self.turns[-1][1] = event.timestamp
            elif kind == AGENT_TURN:
                # The turn that started the run began before it, outside its trace.
                self.turns.append([self.started_at or event.timestamp, event.timestamp])
            return
        node = self.nodes.setdefault(
            str(event.node_id),
            {
                "instance_id": None,
                "started_at": None,
                "ended_at": None,
                "doing": None,
                "last": None,
                "waiting": 0,
                "instances": [],
            },
        )
        if kind == EventType.NODE_STATE:
            if event.instance_id != node["instance_id"]:
                node.update(instance_id=event.instance_id, started_at=None, ended_at=None, doing=None, last=None, waiting=0)
                node["instances"].append(
                    {"instance_id": event.instance_id, "started_at": None, "ended_at": None, "state": "pending", "outcome": None}
                )
            state = payload.get("state")
            instance = node["instances"][-1]
            instance["state"] = state
            if state == "running" and payload.get("previous") == "starting":
                node.update(started_at=event.timestamp, waiting=0)
                instance["started_at"] = event.timestamp
            elif state in ENDED:
                node.update(ended_at=event.timestamp, doing=None)
                instance.update(ended_at=event.timestamp, outcome=payload.get("outcome"))
        elif kind == EventType.MODEL_STARTED and payload.get("side") is None:
            node["doing"] = {"kind": "model", "since": event.timestamp}
        elif kind == EventType.MODEL_FINISHED and payload.get("side") is None:
            node["doing"] = None
        elif kind == EventType.TOOL_STARTED:
            arguments = json.dumps(payload.get("arguments") or {}, ensure_ascii=False, default=str)
            arguments = arguments if len(arguments) <= 160 else arguments[:159] + "…"
            node["doing"] = {"kind": "tool", "tool": payload.get("tool"), "arguments": arguments, "since": event.timestamp}
        elif kind == EventType.TOOL_FINISHED:
            node["doing"] = None
            node["last"] = {"tool": payload.get("tool"), "is_error": bool(payload.get("is_error")), "time": event.timestamp}
        elif kind == EventType.NODE_MESSAGE:
            sender, refs = str(payload.get("sender")), payload.get("refs")
            if sender != MAIN_AGENT_ID:
                self.messages.append([event.timestamp, sender, str(event.node_id), refs if isinstance(refs, list) else []])
            if node["started_at"] is None and node["ended_at"] is None:
                node["waiting"] += 1


@dataclass
class History:
    """A conversation that is not open, as its traces and files tell it (`Hub.history`); read only."""

    session_id: str
    title: str
    folder: Path
    # Its transcripts and run picture, every traced event reduced as the TUI reduces them live.
    view: ViewState
    tracker: NodeTracker
    # Its current run's graph file and every node's last traced state, in the shape of a `values` snapshot.
    values: dict[str, Any] | None
    # The traces and graph file it was made from, with their modification times: made again when they change.
    signature: tuple[tuple[str, int], ...]
    keys: EntryKeys = field(default_factory=EntryKeys)
    # A conversation that is not open has no edits waiting for a commit.
    draft: dict[str, Any] | None = None
    # The node types it is read with: those every conversation has.
    catalog: list[dict[str, Any]] = field(default_factory=_builtin_catalog)


class Conversation:
    """One open conversation: its worker, and what the worker has reported."""

    def __init__(self, hub: Hub, *, session_id: str | None, launch: Launch | None, start_robot: bool) -> None:
        self.hub = hub
        # None until a new conversation's worker says which it is.
        self.session_id = session_id
        self.launch = launch
        self.start_robot = start_robot
        # opening, open, closing; a conversation that closed or failed is no longer the hub's.
        self.phase = "opening"
        self.view = ViewState()
        self.title = ""
        self.model = ""
        self.status: dict[str, Any] = {}
        self.values: dict[str, Any] | None = None
        self.draft: dict[str, Any] | None = None
        self.catalog: list[dict[str, Any]] = []
        # The calls waiting for the user, by call id: {"tool", "text", "time"}.
        self.approvals: dict[str, dict[str, Any]] = {}
        self.tracker = NodeTracker(None)
        # When the main agent's current turn started (the event's time); None while it sleeps.
        self.turn_started_at: float | None = None
        self.keys = EntryKeys()
        self.epoch = next(_EPOCHS)
        self.revision = 0
        self.log_path = hub.web_dir / f"{session_id or 'new-' + uuid.uuid4().hex[:12]}.log"
        self.opened: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._process: asyncio.subprocess.Process | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._replies: dict[int, asyncio.Future[Any]] = {}
        self._next_id = 0
        self._receiving: asyncio.Task[None] | None = None
        self._robot: tuple[float, dict[str, Any] | None] = (0.0, None)

    @property
    def folder(self) -> Path:
        assert self.session_id is not None
        return session_dir(self.hub.workspace, self.session_id)

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process is not None else None

    # -- the worker -------------------------------------------------------------------------------------

    async def start(self) -> None:
        """Start the worker, and wait until its conversation is open. Raises ConversationError, with why, when it
        does not open."""
        hub_end, worker_end = socket.socketpair()
        arguments = ["--workspace", str(self.hub.workspace), "--socket", str(worker_end.fileno())]
        if self.session_id is not None:
            arguments += ["--session", self.session_id]
        if self.launch is not None:
            arguments += ["--launch", json.dumps({"driver": self.launch.driver, "config": self.launch.config})]
        if not self.start_robot:
            arguments.append("--no-robot")
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("ab") as log:
            self._process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "web.worker",
                *arguments,
                cwd=_REPOSITORY,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                pass_fds=(worker_end.fileno(),),
                # Its own session: a Ctrl+C at the server's terminal is the server's to handle, not the worker's,
                # its simulation's or its nodes'.
                start_new_session=True,
            )
        worker_end.close()
        reader, self._writer = await asyncio.open_connection(sock=hub_end, limit=LINE_LIMIT)
        self._receiving = asyncio.create_task(self._receive(reader))
        await self.opened

    async def request(self, op: Op, **args: Any) -> Any:
        """Have the worker carry out a command (web/protocol.py); its result. Raises ConversationError when it fails."""
        if self.phase != "open" or self._writer is None:
            raise ConversationError(f"conversation {self.session_id!r} is {self.phase}")
        self._next_id += 1
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._replies[self._next_id] = future
        self._writer.write(line(Command(id=self._next_id, op=op, args=args)))
        await self._writer.drain()
        return await future

    async def close(self) -> None:
        """Close the conversation as the TUI quits, and wait for the worker to end; ended after `_CLOSE_TIMEOUT`."""
        if self.phase == "closing":
            return
        self.phase = "closing"
        self.changed()
        process = self._process
        assert process is not None
        if self._writer is not None:
            self._next_id += 1
            self._writer.write(line(Command(id=self._next_id, op="close")))
            try:
                await self._writer.drain()
            except ConnectionError:
                pass
        try:
            await asyncio.wait_for(process.wait(), _CLOSE_TIMEOUT)
        except TimeoutError:
            logger.warning("conversation %s did not close in %.0f s; ending its worker", self.session_id, _CLOSE_TIMEOUT)
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 20.0)
            except TimeoutError:
                process.kill()
                await process.wait()
        if self._receiving is not None:
            await asyncio.gather(self._receiving, return_exceptions=True)

    async def _receive(self, reader: asyncio.StreamReader) -> None:
        """Take the worker's lines until it ends; then the conversation is no longer open."""
        while data := await reader.readline():
            message = parse_from_worker(data)
            if isinstance(message, Report):
                self._on_report(message)
            else:
                future = self._replies.pop(message.reply, None)
                if future is not None and not future.done():
                    if message.ok:
                        future.set_result(message.result)
                    else:
                        future.set_exception(ConversationError(message.error))
        assert self._process is not None
        code = await self._process.wait()
        where = self.log_path.relative_to(self.hub.workspace).as_posix()
        error = None if self.phase == "closing" else f"its process ended (exit code {code}); its output is in {where}"
        for future in self._replies.values():
            if not future.done():
                future.set_exception(ConversationError(f"conversation {self.session_id!r} is closed"))
        if not self.opened.done():
            self.opened.set_exception(ConversationError(f"the conversation did not open: {error}"))
        self.hub.forget(self, error)

    # -- reports ----------------------------------------------------------------------------------------

    def changed(self) -> None:
        self.revision += 1
        self.hub.wake()

    def _on_report(self, message: Report) -> None:
        data = message.data
        match message.report:
            case "hello":
                self._hello(data)
            case "failed":
                if not self.opened.done():
                    self.opened.set_exception(ConversationError(data["error"]))
            case "event":
                self._on_event(Event.from_dict(data))
            case "values":
                if data["run_id"] == self.view.run_id:
                    self.values = data["payload"]
                    self.view.accept_values(data["run_id"], data["payload"])
            case "draft":
                self.draft = data if data["run_id"] == self.view.run_id and data["status"]["has_changes"] else None
            case "status":
                self._on_status(data)
            case "approval":
                self.approvals[data["call_id"]] = {"tool": data["tool"], "text": data["text"], "time": time.time()}
                self.view.note(f"the main agent asks to run {data['tool']}:\n{data['text']}", "warn")
                self.hub.alert(self, "approval", f"The main agent asks to run {data['tool']}")
            case "approved":
                self.approvals.pop(data["call_id"], None)
        self.changed()

    def _hello(self, data: dict[str, Any]) -> None:
        """The conversation is open: its stored conversation, then what its run's nodes did before `since`."""
        session_id = str(data["session_id"])
        if self.session_id is None:
            self.session_id = session_id
            named = self.hub.web_dir / f"{session_id}.log"
            self.log_path.rename(named)
            self.log_path = named
        self.title, self.model, self.catalog = data["title"], data["model"], data["catalog"]
        view = self.view
        view.reset(session_id, self.title)
        view.workspace = self.hub.workspace.name
        view.model = self.model
        view.load_history([Message.model_validate(message) for message in data["history"]])
        # Open from here on: the status may ask the worker for the picture of a run that has ended.
        self.phase = "open"
        self._on_status(data["status"])
        run_id = view.run_id
        traced = _read_trace(trace_file(self.folder, run_id)) if run_id is not None else []
        earlier = [event for event in traced if event.timestamp < data["since"]]
        view.replay(earlier)
        # The tracker also hears what the main agent said before the run: what its first commit was meant to do.
        before = (event for event in _read_trace(trace_file(self.folder, None)) if event.timestamp < data["since"])
        for event in heapq.merge(before, earlier, key=lambda event: event.timestamp):
            self.tracker.accept(event)
        view.note(f"session {session_id} opened in the browser" + (f": {self.title}" if self.title else ""), "session")
        self.hub.conversations[session_id] = self
        self.opened.set_result(None)

    def _on_status(self, status: dict[str, Any]) -> None:
        previous, self.status = self.status, status
        self.title = status["title"]
        self.view.session_title = self.title
        if status["run_id"] != self.view.run_id:
            # A new current run: its picture starts over, as the TUI's sidebar does when it follows another run.
            self.view.run_id = status["run_id"]
            self.view.nodes.clear()
            self.values, self.draft = None, None
            # Its start as the runtime has it: its run.started event came before the status naming it.
            started = status["run"]["started_at"] if status["run"] is not None else None
            self.tracker = NodeTracker(status["run_id"], started, said=self.tracker.said)
        run = status["run"]
        self.view.run_status = run["status"] if run is not None else "ended" if status["run_id"] else ""
        if status["run_id"] is not None and run is None and self.values is None and self.phase == "open":
            # A run that ended before the conversation was opened: no `values` stream, but storage has its picture.
            self.hub.background(self._picture(status["run_id"]))
        self._simulation_notes((previous.get("simulation") or {}).get("phase"), status.get("simulation"))

    def _simulation_notes(self, before: str | None, simulation: dict[str, Any] | None) -> None:
        """Say in the transcript when the simulation starts, is up, fails to start or ends, as the TUI does."""
        phase = simulation["phase"] if simulation is not None else None
        if phase == before or simulation is None:
            return
        log = (self.folder / "robot" / "simulation.log").relative_to(self.hub.workspace).as_posix()
        if phase in ("starting", "resetting") and before != "resetting":
            self.view.note(f"starting the simulation ({simulation['driver']}); its output goes to {log}", "robot")
        elif phase == "running" and before in (None, "starting", "resetting"):
            bodies = ", ".join(body_names(self.folder))
            self.view.note(f"the simulation is up at tick {simulation['tick']}; its bodies: {bodies}", "robot")
        elif phase == "exited" and before in ("starting", "resetting"):
            self.view.note(
                "the simulation failed to start: its process ended before the first snapshot. Why is near the end of "
                f"its log, in the last Traceback or 'robot:' line: {log}",
                "error",
            )
        elif phase == "exited":
            self.view.note(f"the simulation ended (exit code {simulation['exit_code']}); its log is {log}", "robot")

    def _on_event(self, event: Event) -> None:
        self.view.accept(event)
        kind, payload = event.type, event.payload
        if kind == AGENT_TURN:
            self.turn_started_at = event.timestamp if payload.get("phase") == "started" else None
        elif kind == EventType.GRAPH_PATCHED:
            # A commit can register a node type the main agent wrote.
            self.hub.background(self._refresh_catalog())
        self.tracker.accept(event)
        if event.run_id == self.view.run_id and event.node_id is not None:
            self._pulse_of(event)

    def _pulse_of(self, event: Event) -> None:
        """A message crossing the graph, to show it travelling; and a node's question, which wants the user."""
        node_id, payload = str(event.node_id), event.payload
        match event.type:
            case EventType.NODE_MESSAGE:
                self._pulse(str(payload.get("sender")), node_id, "message", event.timestamp)
            case EventType.NODE_ASK:
                self._pulse(node_id, MAIN_AGENT_ID, "question", event.timestamp)
                self.hub.alert(self, "question", f"{node_id} asks: {payload.get('question', '')}")
            case EventType.NODE_REPORT:
                self._pulse(node_id, MAIN_AGENT_ID, "report", event.timestamp)
            case EventType.NODE_ANSWER:
                self._pulse(MAIN_AGENT_ID, node_id, "answer", event.timestamp)

    def _pulse(self, sender: str, receiver: str, what: str, at: float) -> None:
        assert self.session_id is not None
        self.hub.pulse(self.session_id, {"from": sender, "to": receiver, "what": what, "time": at})

    async def _picture(self, run_id: str) -> None:
        try:
            picture = await self.request("picture", run_id=run_id)
        except ConversationError:
            return
        if picture is None or run_id != self.view.run_id:
            return
        self.values = picture["values"]
        self.view.accept_values(run_id, picture["values"])
        self.view.run_status = picture["status"]
        self.tracker.started_at = self.tracker.started_at or picture["started_at"]
        self.changed()

    async def _refresh_catalog(self) -> None:
        try:
            self.catalog = await self.request("catalog")
        except ConversationError:
            return
        self.changed()

    # -- the robot ---------------------------------------------------------------------------------------

    def robot(self) -> dict[str, Any] | None:
        """The robot as its files show it now (web/robot_view.py); browsers watching the conversation share it."""
        taken, view = self._robot
        if time.monotonic() - taken > _ROBOT_VIEW_AGE:
            view = robot_view(self.folder)
            self._robot = (time.monotonic(), view)
        return view


class Hub:
    """The workspace's conversations as the browser sees them, the open ones in workers."""

    def __init__(self, workspace: Path, *, model_services: bool = True) -> None:
        self.workspace = workspace
        self.web_dir = workspace / WEB_DIR
        # The open conversations, by session id; a new one joins once its worker says which it is.
        self.conversations: dict[str, Conversation] = {}
        # Conversations whose worker is starting, counted against `MAX_OPEN`.
        self.opening: set[Conversation] = set()
        # Every conversation of the workspace with its folder, most recently updated first (`refresh_sessions`).
        self.sessions: list[dict[str, Any]] = []
        # Why a conversation's worker ended unexpectedly, by session id, until it is opened again.
        self.errors: dict[str, str] = {}
        self.model_services = ModelServices(workspace / MODEL_SERVICES_DIR) if model_services else None
        self.services: dict[str, dict[str, str]] = {}
        # The workspace has no model provider key: nothing can open until config.json has one.
        self.setup_required = False
        self.listeners: set[Listener] = set()
        self._tasks: set[asyncio.Task[Any]] = set()
        # Conversations that are not open, as made last, by folder (`history`).
        self._histories: dict[str, History] = {}
        # What the user first asked in each conversation, by folder, once asked (`_first_request`).
        self._requests: dict[str, str] = {}

    # -- starting and stopping ---------------------------------------------------------------------------

    async def start(self) -> None:
        """Make the workspace ready, read its conversations, start the model services in the background."""
        self.web_dir.mkdir(parents=True, exist_ok=True)
        init_workspace(self.workspace)
        self.setup_required = api_key_missing(load_config(self.workspace))
        await self.refresh_sessions()
        self.background(self._watch_sessions())
        if self.model_services is not None:
            self.background(self._watch_model_services())

    async def aclose(self) -> None:
        """Close every open conversation, then stop the model services this hub started."""
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        closing = [conversation.close() for conversation in self.conversations.values()]
        await asyncio.gather(*closing, return_exceptions=True)
        if self.model_services is not None and self.model_services.started:
            await asyncio.to_thread(self.model_services.stop)

    def background(self, work: Coroutine[Any, Any, Any]) -> None:
        """Run `work` alongside; it is cancelled when the hub closes."""
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # -- conversations -----------------------------------------------------------------------------------

    async def open(self, session_id: str, *, start_robot: bool = True) -> Conversation:
        """Open a stored conversation in a worker; the one already open as it is."""
        if session_id in self.conversations:
            return self.conversations[session_id]
        if any(conversation.session_id == session_id for conversation in self.opening):
            raise ConversationError(f"conversation {session_id!r} is already opening")
        folder = session_dir(self.workspace, session_id)
        if not state_db_path(folder).is_file():
            renamed = next((entry["folder"] for entry in self.sessions if entry["session_id"] == session_id), None)
            if renamed is not None:
                raise ConversationError(
                    f"conversation {session_id!r} is in the folder sessions/{renamed}; a conversation opens from the "
                    f"folder named by its id, so rename it back to sessions/{session_id} to open it"
                )
            raise ConversationError(f"no conversation {session_id!r} in {self.workspace}")
        holder = await asyncio.to_thread(self._held_elsewhere, folder)
        if holder is not None:
            command = " ".join(holder.cmdline())[:120]
            raise ConversationError(
                f"conversation {session_id!r} is open in another process (pid {holder.pid}: {command}); close it there first"
            )
        self.errors.pop(session_id, None)
        return await self._start(Conversation(self, session_id=session_id, launch=None, start_robot=start_robot))

    async def new(self, launch: Launch | None) -> Conversation:
        """Open a new conversation in a worker; its robot starts from `launch` (none for None)."""
        return await self._start(Conversation(self, session_id=None, launch=launch, start_robot=True))

    async def close(self, session_id: str) -> None:
        await self.conversation(session_id).close()

    async def delete(self, session_id: str) -> None:
        """Remove a conversation with its whole folder. Refused while it is open, here or in another process."""
        if session_id in self.conversations:
            raise ConversationError(f"conversation {session_id!r} is open; close it first")
        folder = session_dir(self.workspace, session_id)
        holder = await asyncio.to_thread(self._held_elsewhere, folder)
        if holder is not None:
            raise ConversationError(f"conversation {session_id!r} is open in another process (pid {holder.pid})")
        await delete_session(self.workspace, session_id)
        for log in self.web_dir.glob(f"{session_id}.log"):
            log.unlink()
        await self.refresh_sessions()

    def conversation(self, session_id: str) -> Conversation:
        """The open conversation `session_id`. Raises ConversationError when it is not open."""
        conversation = self.conversations.get(session_id)
        if conversation is None or conversation.phase != "open":
            raise ConversationError(f"conversation {session_id!r} is not open")
        return conversation

    async def _start(self, conversation: Conversation) -> Conversation:
        if self.setup_required:
            raise ConversationError(
                f"the workspace has no model provider key yet: fill in {self.workspace / 'config.json'} "
                "(or run `emerge` once to be asked for it), then restart the web server"
            )
        if len(self.conversations) + len(self.opening) >= MAX_OPEN:
            raise ConversationError(f"{MAX_OPEN} conversations are open, the most at once; close one first")
        self.opening.add(conversation)
        self.wake()
        try:
            await conversation.start()
        finally:
            self.opening.discard(conversation)
        await self.refresh_sessions()
        return conversation

    def forget(self, conversation: Conversation, error: str | None) -> None:
        """A worker has ended: its conversation is no longer open; `error` says why when nobody closed it."""
        if conversation.session_id is not None and self.conversations.get(conversation.session_id) is conversation:
            del self.conversations[conversation.session_id]
            if error is not None:
                self.errors[conversation.session_id] = error
                self.alert(conversation, "error", f"The conversation stopped: {error}")
        self.background(self.refresh_sessions())

    def _held_elsewhere(self, folder: Path) -> psutil.Process | None:
        """A process other than this server and its workers that has the conversation's database open, like a TUI."""
        database = str(state_db_path(folder).resolve())
        ours = {os.getpid(), *(c.pid for c in (*self.conversations.values(), *self.opening) if c.pid is not None)}
        for process in psutil.process_iter(["uids"]):
            if process.pid in ours or process.info["uids"] is None or process.info["uids"].real != os.getuid():
                continue
            try:
                if any(file.path == database for file in process.open_files()):
                    return process
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
        return None

    # -- the list of conversations ------------------------------------------------------------------------

    async def refresh_sessions(self) -> None:
        """Read the workspace's conversations again, most recently updated first, as `list_sessions` orders them,
        each with its folder (a folder renamed by hand no longer bears its conversation's id, and neither front
        end opens it, but its files can still be looked at) and what the user first asked in it, which names a
        conversation that has no title."""
        directory = sessions_dir(self.workspace)
        listed = []
        for folder in sorted(path for path in directory.iterdir() if path.is_dir()) if directory.is_dir() else []:
            summary = await read_session(folder)
            if summary is None:
                continue
            record = summary.session
            launch = read_launch(folder)
            listed.append(
                {
                    "session_id": record.id,
                    "folder": folder.name,
                    "title": record.title,
                    "status": record.status,
                    "created_at": record.created_at,
                    "updated_at": record.updated_at,
                    "runs": [{"run_id": run.id, "status": run.status} for run in summary.runs],
                    "current_run_id": record.current_run_id,
                    "launch": None if launch is None else {"driver": launch.driver, "config": launch.config},
                    "request": self._first_request(folder),
                }
            )
        listed.sort(key=lambda entry: (entry["updated_at"], entry["session_id"]), reverse=True)
        if listed != self.sessions:
            self.sessions = listed
            self.wake()

    def _first_request(self, folder: Path) -> str | None:
        """The first message the user sent the main agent in the conversation, from the start of its trace."""
        known = self._requests.get(folder.name)
        trace = trace_file(folder, None)
        if known is not None or not trace.is_file():
            return known
        with trace.open(encoding="utf-8") as lines:
            for text in lines:
                event = json.loads(text)
                payload = event.get("payload") or {}
                if event.get("type") != EventType.AGENT_MESSAGE or event.get("node_id") is not None:
                    continue
                said = str(payload.get("text") or "").strip()
                # What the main agent is told besides (the run it is in, a node's report) comes bracketed.
                if payload.get("role") == "user" and said and not said.startswith("["):
                    self._requests[folder.name] = said
                    return said
        return None

    async def _watch_sessions(self) -> None:
        while True:
            await asyncio.sleep(_SESSIONS_INTERVAL)
            await self.refresh_sessions()

    # -- conversations that are not open -----------------------------------------------------------------

    def history(self, name: str) -> History:
        """The conversation in sessions/<name>, not open, as its traces and files tell it: its transcripts, every
        event it traced reduced by a fresh `ViewState` as it would be live, and its current run's graph file with
        every node's last traced state. Made again only when a trace or the graph file changed; runs in a thread
        (a conversation's traces run to a few megabytes). Raises ConversationError for a folder not listed."""
        entry = next((entry for entry in self.sessions if entry["folder"] == name), None)
        if entry is None:
            raise ConversationError(f"no conversation folder {name!r} in {self.workspace}")
        folder = session_dir(self.workspace, name)
        run_id = entry["current_run_id"]
        paths = [trace_file(folder, None), *(trace_file(folder, run["run_id"]) for run in entry["runs"])]
        if run_id is not None:
            paths.append(graph_file(folder, run_id))
        signature = tuple((str(path), path.stat().st_mtime_ns) for path in paths if path.is_file())
        made = self._histories.get(name)
        if made is not None and made.signature == signature:
            return made
        # Each trace is in the order its events arrived, which is what a live view saw; stamped in different
        # processes, their timestamps are not quite in that order. The traces are interleaved by time, each kept whole.
        traces = [_read_trace(path) for path in paths if path.name.endswith(".jsonl")]
        view, tracker = ViewState(), NodeTracker(run_id)
        view.reset(entry["session_id"], entry["title"])
        view.run_id = run_id
        for event in heapq.merge(*traces, key=lambda event: event.timestamp):
            view.accept(event)
            tracker.accept(event)
        view.run_status = next((run["status"] for run in entry["runs"] if run["run_id"] == run_id), "")
        values = None
        graph_path = graph_file(folder, run_id) if run_id is not None else None
        if graph_path is not None and graph_path.is_file():
            spec = json.loads(graph_path.read_text(encoding="utf-8"))
            nodes = {}
            for node_id in spec.get("nodes", {}):
                state = view.nodes.get(node_id, {})
                nodes[node_id] = {
                    "instance_id": tracker.nodes.get(node_id, {}).get("instance_id") or "",
                    "state": state.get("state", "pending"),
                    "outcome": state.get("outcome"),
                    "reason": state.get("reason", ""),
                    "error": state.get("error"),
                }
            values = {"graph_version": spec.get("graph_version", 0), "graph": spec, "nodes": nodes}
        made = History(entry["session_id"], entry["title"], folder, view, tracker, values, signature)
        self._histories[name] = made
        while len(self._histories) > _HISTORIES:
            del self._histories[next(iter(self._histories))]
        return made

    # -- the model services -----------------------------------------------------------------------------

    async def _watch_model_services(self) -> None:
        """Start the model services, then keep how each one stands, as the TUI does."""
        assert self.model_services is not None
        await self.model_services.start()
        while True:
            services = {
                name: {"phase": status.phase, "detail": status.detail}
                for name, status in (await self.model_services.statuses()).items()
            }
            if services != self.services:
                self.services = services
                self.wake()
            await asyncio.sleep(2.0)

    # -- browsers ---------------------------------------------------------------------------------------

    def wake(self) -> None:
        for listener in self.listeners:
            listener.wake()

    def pulse(self, session_id: str, pulse: dict[str, Any]) -> None:
        for listener in self.listeners:
            listener.pulse(session_id, pulse)

    def alert(self, conversation: Conversation, kind: Literal["approval", "question", "error"], text: str) -> None:
        """Something that wants the user, wherever they look: an approval, a node's question, a conversation that
        stopped. Sent to every browser as a pulse of the conversation's, which shows it as a notification."""
        if conversation.session_id is not None:
            alert = {"alert": kind, "text": text, "title": conversation.title, "time": time.time()}
            self.pulse(conversation.session_id, alert)
