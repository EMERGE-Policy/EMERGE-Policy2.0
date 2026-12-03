"""One conversation, open in a process of its own for the browser: its application and its simulation.

The hub starts `python -m web.worker` for every conversation it opens and talks to it over a socket pair
(web/protocol.py). The worker does for its conversation what the TUI does for its one (tui/app.py): it creates
the `Application` on the conversation, starts its simulation from the recorded launch (or records a new one
first), follows the current run's `values` stream, asks the user through the hub before calls that act on the
real world, and carries out the user's messages and commands. It reports every event of the conversation from
the moment it is open; what came before is in the stored conversation, sent once in `hello`, and in the run's
trace, which the hub reads itself.

A process per conversation keeps conversations apart the way separate TUIs would: each has its own event loop,
its node processes and its simulation, and one that fails takes no other with it. The worker runs in a session
of its own, so a Ctrl+C meant for the web server reaches neither it nor its simulation and nodes; the hub
closes them.

It closes the way the TUI quits, on the hub's `close`, on the socket closing (the hub is gone) or on SIGTERM:
the application first (open runs carry on when the conversation is opened again), then the simulation.

    python -m web.worker --workspace W --socket FD [--session S] [--launch JSON] [--no-robot]

Without `--session` it opens a new conversation, whose robot is `--launch` (none without it).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import socket
import sys
import time
from pathlib import Path
from typing import Any

from emerge.agent import ApprovalRequest, Decision, PermissionMode
from emerge.agent.control import ControlAction
from emerge.application import Application
from emerge.callbacks import CallbackHandler
from emerge.events import Event
from emerge.exceptions import RuntimeControlError
from emerge.graph.spec import graph_spec_from_graph
from emerge.runtime import VALUES_EVENT
from emerge.storage.artifacts import graph_file
from robot import Launch, SimulationProcess, read_launch, record_launch
from web.protocol import LINE_LIMIT, Command, Reply, Report, ReportKind, line

logger = logging.getLogger(__name__)

# How often the worker looks at what it reports without an event: the run it follows, the graph file, the
# simulation's phase and tick.
_LOOK_INTERVAL = 0.25


class EventReports(CallbackHandler):
    """Reports every event from `since` on; those before are in the stored conversation and the run's trace."""

    def __init__(self, worker: Worker) -> None:
        self.worker = worker
        # None until the conversation is open and its history taken.
        self.since: float | None = None

    async def on_event(self, event: Event) -> None:
        if self.since is not None and event.timestamp >= self.since:
            self.worker.report("event", **event.to_dict())


class Worker:
    """The conversation's application and simulation, driven by the hub's commands."""

    def __init__(self, workspace: Path, session_id: str | None, launch: Launch | None, start_robot: bool) -> None:
        self.workspace = workspace
        self.session_id = session_id
        self.launch = launch
        self.start_robot_at_open = start_robot
        self.events = EventReports(self)
        self.app: Application | None = None
        self.simulation: SimulationProcess | None = None
        self.title = ""
        self.resetting = False
        # Calls waiting for the user, by call id.
        self.approvals: dict[str, asyncio.Future[Decision]] = {}
        self.closing = asyncio.Event()
        self._outbox: asyncio.Queue[bytes] = asyncio.Queue()
        self._commands: set[asyncio.Task[None]] = set()

    def report(self, kind: ReportKind, **data: Any) -> None:
        """Send a report; reports leave in the order they are made."""
        self._outbox.put_nowait(line(Report(report=kind, data=data)))

    # -- running ------------------------------------------------------------------------------------

    async def run(self, connection: socket.socket) -> int:
        reader, writer = await asyncio.open_connection(sock=connection, limit=LINE_LIMIT)
        sender = asyncio.create_task(self._send(writer))
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, self.closing.set)
        try:
            self.app = await Application.create(
                self.workspace,
                session_id=self.session_id,
                new_session=self.session_id is None,
                handlers=(self.events,),
            )
        except Exception as e:  # why the conversation did not open is the user's to see, in the browser
            logger.exception("the conversation did not open")
            self.report("failed", error=str(e) or type(e).__name__)
            await self._flush(sender, writer)
            return 1
        app = self.app
        app.set_approver(self._approve)
        session = app.session
        assert session is not None
        self.title = session.record.title
        if self.launch is not None:
            # A new conversation's robot: recorded, so reopening the conversation carries it on.
            record_launch(app.session_dir, self.launch)
            self.simulation = SimulationProcess(app.session_dir, self.launch)
        elif self.start_robot_at_open and (recorded := read_launch(app.session_dir)) is not None:
            self.simulation = SimulationProcess(app.session_dir, recorded)
        # Reported from this moment on; the history up to it goes in `hello`, so nothing comes twice.
        self.events.since = time.time()
        self.report(
            "hello",
            session_id=session.id,
            title=self.title,
            model=app.config.model.name,
            since=self.events.since,
            history=[message.model_dump(mode="json") for message in session.history.flatten_messages()],
            catalog=[entry.to_dict() for entry in app.registry.catalog()],
            status=self.status(),
        )
        commands = asyncio.create_task(self._read(reader))
        looking = asyncio.create_task(self._look())
        try:
            await self.closing.wait()
        finally:
            app.set_approver(None)
            for task in (commands, looking, *self._commands):
                task.cancel()
            await asyncio.gather(commands, looking, *self._commands, return_exceptions=True)
            await app.aclose()
            await self._stop_robot()
            await self._flush(sender, writer)
        return 0

    async def _send(self, writer: asyncio.StreamWriter) -> None:
        while True:
            writer.write(await self._outbox.get())
            if self._outbox.empty():
                await writer.drain()

    async def _flush(self, sender: asyncio.Task[None], writer: asyncio.StreamWriter) -> None:
        """Send what is still queued, then close the connection."""
        while not self._outbox.empty():
            writer.write(self._outbox.get_nowait())
        sender.cancel()
        await asyncio.gather(sender, return_exceptions=True)
        try:
            await writer.drain()
            writer.close()
        except ConnectionError:
            # The hub is gone; there is nobody left to tell.
            pass

    async def _read(self, reader: asyncio.StreamReader) -> None:
        """Carry out the hub's commands, each in a task of its own, so an approval is answered while a reset runs.
        The connection closing means the hub is gone: the conversation closes."""
        while data := await reader.readline():
            command = Command.model_validate_json(data)
            task = asyncio.create_task(self._carry_out(command))
            self._commands.add(task)
            task.add_done_callback(self._commands.discard)
        self.closing.set()

    async def _carry_out(self, command: Command) -> None:
        try:
            result = await self._execute(command.op, command.args)
        except Exception as e:  # a command that fails is answered with why; the conversation carries on
            logger.warning("command %s failed: %s", command.op, e)
            reply = Reply(reply=command.id, ok=False, error=str(e) or type(e).__name__)
        else:
            reply = Reply(reply=command.id, ok=True, result=result)
        self._outbox.put_nowait(line(reply))

    async def _execute(self, op: str, args: dict[str, Any]) -> Any:
        app = self.app
        assert app is not None and app.agent is not None and app.storage is not None and app.runtime is not None
        match op:
            case "submit":
                text = str(args["text"])
                if not self.title:
                    # As the TUI does: the first message names the conversation.
                    await self._rename(" ".join(text.split())[:60])
                await app.agent.submit(text)
            case "control":
                action: ControlAction = args["action"]
                result = await app.agent.control(action, args.get("node_id"))
                return {"done": result.done, "text": result.text}
            case "permissions":
                mode: PermissionMode = args["mode"]
                app.agent.set_permission_mode(mode)
                if mode == "full":
                    # Full access allows what is waiting, as it would never have been asked.
                    for future in self.approvals.values():
                        if not future.done():
                            future.set_result("once")
            case "approve":
                future = self.approvals.get(args["call_id"])
                if future is None:
                    raise RuntimeControlError(
                        f"no call {args['call_id']!r} waits for approval; it was answered or its turn ended"
                    )
                if not future.done():
                    future.set_result(args["decision"])
            case "rename":
                await self._rename(str(args["title"]).strip())
            case "start_robot":
                if self.simulation is not None and self.simulation.status.phase != "exited":
                    raise RuntimeControlError("the simulation is already running")
                launch = read_launch(app.session_dir)
                if launch is None:
                    raise RuntimeControlError("this conversation has no robot")
                self.simulation = SimulationProcess(app.session_dir, launch)
            case "reset_robot":
                await self._reset_robot()
            case "node_detail":
                return (await app.runtime.node_detail(args["run_id"], args["node_id"])).model_dump(mode="json")
            case "picture":
                return await self._picture(args["run_id"])
            case "catalog":
                return [entry.to_dict() for entry in app.registry.catalog()]
            case "close":
                self.closing.set()
        return None

    async def _picture(self, run_id: str) -> dict[str, Any] | None:
        """A run the runtime does not hold, as storage has it: its status and, in the shape of the `values`
        snapshot (`RuntimeService` makes those for the runs it holds), its graph and every node's state."""
        assert self.app is not None and self.app.storage is not None
        storage = self.app.storage
        record, graph = await storage.get_run(run_id), await storage.load_graph(run_id)
        if record is None or graph is None:
            return None
        states = {(state.node_id, state.instance_id): state for state in await storage.node_states(run_id)}
        nodes = {}
        for spec in graph.nodes:
            state = states.get((spec.id, spec.instance_id))
            nodes[spec.id] = {
                "instance_id": spec.instance_id,
                "state": state.state if state is not None else "pending",
                "outcome": state.outcome if state is not None else None,
                "reason": state.reason if state is not None else "",
                "error": state.error if state is not None else None,
            }
        spec = graph_spec_from_graph(graph).model_dump(mode="json", exclude_none=True)
        values = {"graph_version": graph.version, "graph": spec, "nodes": nodes}
        return {"status": record.status, "started_at": record.started_at, "values": values}

    async def _rename(self, title: str) -> None:
        assert self.app is not None and self.app.storage is not None
        await self.app.storage.update_session(title=title)
        self.title = title

    # -- what is reported without an event ------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        """How the conversation stands: its title, the main agent, the current run and the simulation."""
        app = self.app
        assert app is not None and app.agent is not None and app.session is not None and app.runtime is not None
        folder = app.session_dir
        run_id = app.session.current_run_id
        run = next((run for run in app.runtime.runs() if run.run_id == run_id), None)
        simulation = None
        if self.simulation is not None:
            status = self.simulation.status
            simulation = {
                "driver": self.simulation.launch.driver,
                "config": self.simulation.launch.config,
                "phase": "resetting" if self.resetting else status.phase,
                "exit_code": status.exit_code,
                "tick": self.simulation.tick,
            }
        return {
            "title": self.title,
            "agent_status": app.agent.status,
            "permission_mode": app.agent.permission_mode,
            "run_id": run_id,
            "run": run.model_dump(mode="json") if run is not None else None,
            "simulation": simulation,
            "launch": None if (launch := read_launch(folder)) is None else {"driver": launch.driver, "config": launch.config},
        }

    async def _look(self) -> None:
        """Report what changes without an event of its own: the status, the run followed, its graph file."""
        app = self.app
        assert app is not None and app.session is not None and app.runtime is not None
        reported: dict[str, Any] = {}
        followed: str | None = None
        following: asyncio.Task[None] | None = None
        # The graph file's modification time when its status was last reported.
        draft_seen: tuple[str, int] | None = None
        try:
            while True:
                run_id = app.session.current_run_id
                if run_id != followed:
                    if following is not None:
                        following.cancel()
                        await asyncio.gather(following, return_exceptions=True)
                    followed, following = run_id, self._follow(run_id) if run_id is not None else None
                status = self.status()
                if status != reported:
                    reported = status
                    self.report("status", **status)
                if run_id is not None and status["run"] is not None:
                    path = graph_file(app.session_dir, run_id)
                    seen = (run_id, path.stat().st_mtime_ns if path.is_file() else 0)
                    if seen != draft_seen:
                        draft_seen = seen
                        self._report_draft(run_id, path)
                await asyncio.sleep(_LOOK_INTERVAL)
        finally:
            if following is not None:
                following.cancel()
                await asyncio.gather(following, return_exceptions=True)

    def _follow(self, run_id: str) -> asyncio.Task[None] | None:
        """Report the run's `values` snapshots, as the TUI's sidebar follows them; None for a run not open here."""
        assert self.app is not None and self.app.runtime is not None
        try:
            subscription = self.app.runtime.stream(run_id, ["values"])
        except RuntimeControlError:
            return None

        async def follow() -> None:
            async with subscription:
                async for event in subscription:
                    if event.type == VALUES_EVENT:
                        self.report("values", run_id=run_id, payload=event.payload)

        return asyncio.create_task(follow(), name=f"web-values:{run_id}")

    def _report_draft(self, run_id: str, path: Path) -> None:
        """The run's graph file against the committed graph: what the main agent has drawn and not committed."""
        assert self.app is not None and self.app.runtime is not None
        try:
            status = self.app.runtime.graph_file_status(run_id)
        except RuntimeControlError:
            return
        try:
            draft = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            # Being written, or not a graph yet: the status says why.
            draft = None
        self.report("draft", run_id=run_id, status=status.model_dump(mode="json"), draft=draft)

    # -- approvals ------------------------------------------------------------------------------------

    async def _approve(self, request: ApprovalRequest) -> Decision:
        """Ask the user, through the hub, whether one call may run; the main agent's call waits for the answer."""
        future: asyncio.Future[Decision] = asyncio.get_running_loop().create_future()
        self.approvals[request.call_id] = future
        self.report("approval", call_id=request.call_id, tool=request.tool, text=request.text)
        try:
            return await future
        finally:
            # Answered, or the turn ended while asking (interrupted, the conversation closing).
            del self.approvals[request.call_id]
            self.report("approved", call_id=request.call_id)

    # -- the robot --------------------------------------------------------------------------------------

    async def _stop_robot(self) -> None:
        simulation, self.simulation = self.simulation, None
        if simulation is not None and simulation.status.phase != "exited":
            await asyncio.to_thread(simulation.stop)

    async def _reset_robot(self) -> None:
        """Start the robot's world over, as the TUI's /reset: stop the simulation, record its launch again, start it.
        Works as well when the simulation has ended by itself."""
        assert self.app is not None
        if self.resetting:
            raise RuntimeControlError("the robot is already being reset")
        launch = read_launch(self.app.session_dir)
        if launch is None:
            raise RuntimeControlError("this conversation has no robot to reset")
        self.resetting = True
        try:
            # Stopped before the launch is recorded again: a running simulation saves its scene after every tick.
            await self._stop_robot()
            record_launch(self.app.session_dir, launch)
            self.simulation = SimulationProcess(self.app.session_dir, launch)
        finally:
            self.resetting = False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m web.worker", description="One conversation of the web front end.")
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--socket", type=int, required=True, help="file descriptor of the connection to the hub")
    parser.add_argument("--session", help="the conversation to open; a new one without it")
    parser.add_argument("--launch", help="a new conversation's robot: {\"driver\", \"config\"} as JSON")
    parser.add_argument("--no-robot", action="store_true", help="open without starting the recorded simulation")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    launch = None
    if args.launch:
        value = json.loads(args.launch)
        launch = Launch(value["driver"], dict(value["config"]))
    worker = Worker(args.workspace.resolve(), args.session, launch, start_robot=not args.no_robot)
    return asyncio.run(worker.run(socket.socket(fileno=args.socket)))


if __name__ == "__main__":
    sys.exit(main())
