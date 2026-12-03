"""The full-screen TUI (prompt_toolkit + rich), laid out like 1.0's: header, conversation, sidebar,
input box, footer, and a palette of slash commands.

It draws what it is told and asks the application for everything else: a callback handler feeds
`ViewState` with events, a `values` stream subscription keeps the sidebar's run picture current, and
commands go through the main agent (`control`, `submit`) or the runtime's public calls. The user can
keep typing while the main agent works; messages go to its inbox.

The conversation pane shows the main agent's transcript, where every node of the current run starting and
ending takes a line. `/view <node>` switches it to that node's own transcript, as detailed as the main
agent's and telling what the node's log tells (emerge/runtime/transcript.py): its agent's thinking, replies
and tool calls, its log records, its changes of state, and, set off in colors of their own, what reached it
(its task, the messages and answers of the main agent and of the nodes connected to it) and what it sent
(questions, reports, messages to the nodes connected to it). What the node did before the screen opened
comes from the run's trace.
`/view main_agent` switches back.

Control: `/stop`, `/pause`, `/resume` (the whole run, or one node) and `/interrupt` (the main
agent's current turn) go through the control channel, never through the model. Ctrl+C copies a
selection; otherwise it quits when nothing runs, and when something runs it stops it (the agent's
turn and the run) and quits once that is confirmed. `/quit` quits at once: the session closes the
usual way and open runs carry on when it is opened again.

The robot: each conversation can have a simulation, run as a process of its own on the conversation's
folder (`robot.SimulationProcess`). /new asks which robot and scene the new conversation starts from;
opening a conversation (/sessions) starts its simulation again where it was; /reset starts it over from
the scene the conversation began in: stopped, its launch recorded again (which drops the saved scene),
started again, since a simulator cannot restart within its own process. Switching or quitting stops it
first. Once a simulation's first snapshot is out, the transcript says it is up, with its bodies. A
simulation whose process ends before that did not start: the transcript says so in red, with where its log is. Not by the exit code: a simulator may end the process itself
while closing (Isaac Sim does), so a failed start can exit with 0.

The model services (model_services/): the TUI starts every service of model_services/config.json when it opens,
in the background, and stops the ones it started when it quits; a service already running is used as it is. The
transcript says as each one is ready, or fails or goes down, with where its output is: the workspace's
model_services/<service>.log. They are the workspace's, not a conversation's: switching conversations leaves them
running.

Permissions (emerge/agent/permissions.py): in the `ask` mode a call that acts on the real world (sending
the robot actions, committing nodes that act on the environment) waits while the palette asks: allow it
this time, allow that tool for the rest of the conversation, or deny it (Esc). In the `full` mode every
call runs without asking. Shift+Tab switches between the two, as does /permissions; the sidebar shows the
mode, in red when it is `full`. Switching to `full` while a call is waiting allows it.
"""

from __future__ import annotations

import asyncio
import difflib
import io
import json
import logging
import sys
import time
from collections import deque
from pathlib import Path
from typing import Any

from prompt_toolkit.application import Application as PromptApplication
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.bindings.scroll import scroll_page_down, scroll_page_up
from prompt_toolkit.layout import ConditionalContainer, Float, FloatContainer, HSplit, Layout, VSplit, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.lexers import Lexer
from prompt_toolkit.patch_stdout import patch_stdout
from prompt_toolkit.widgets import Frame, TextArea
from rich.console import Console
from rich.markdown import Markdown

from emerge.agent import list_sessions
from emerge.agent.permissions import PERMISSION_MODES, ApprovalRequest, Decision, PermissionMode
from emerge.application import Application
from emerge.callbacks import CallbackHandler
from emerge.events import Event
from emerge.exceptions import RuntimeControlError
from emerge.graph.node import MAIN_AGENT_ID
from emerge.graph.visualization import to_text
from emerge.runtime import STATE_MARKS, VALUES_EVENT, Transcript, entry_body, entry_heading
from emerge.runtime.run import ENDED_STATUSES
from emerge.storage.artifacts import node_dir, run_dir, trace_file
from model_services import ModelServices, ServiceStatus
from robot import Launch, SimulationPhase, SimulationProcess, body_names, read_launch, record_launch
from tui.onboarding import Cancelled, Option, ask_choice, choose_robot, prepare_workspace
from tui.selection import CopyTextArea, TerminalClipboard
from tui.state import ENDED, ViewState
from tui.theme import BRAND, style

# The permission modes and the answers to an approval question, in the interface's words.
PERMISSION_LABELS = {
    "ask": "Ask before acting on the real world (sending the robot actions, committing nodes that act on it)",
    "full": "Full access: every call runs without asking",
}
PERMISSION_NOTES = {
    "ask": "permissions: ask. Calls that act on the real world wait for your approval",
    "full": "permissions: full access. Every call runs without asking (Shift+Tab to ask again)",
}
APPROVAL_NOTES = {
    "once": "allowed {tool} this time",
    "always": "allowed {tool} for the rest of this conversation",
    "deny": "denied {tool}",
}

COMMANDS = [
    ("/stop", "Stop the whole run (it ends as stopped), or one node: /stop <node>"),
    ("/pause", "Pause the whole run, or one node: /pause <node>"),
    ("/resume", "Resume the whole run, or one node: /resume <node>"),
    ("/interrupt", "Cancel the main agent's current turn"),
    ("/permissions", "Ask before acting on the real world, or run everything without asking (Shift+Tab)"),
    ("/graph", "Show the current graph, its file and uncommitted edits"),
    ("/status", "Show every node's state, outcome and errors"),
    ("/runs", "Show this session's runs and their artifact folders"),
    ("/nodes", "Show the node types the main agent can use"),
    ("/view", "Show a node's own transcript: /view <node>; /view main_agent comes back"),
    ("/new", "Start a new conversation: choose its robot and scene"),
    ("/sessions", "Open another conversation and carry it on, its robot where it was"),
    ("/reset", "Restart the simulation from the scene this conversation began in"),
    ("/sidebar", "Show or hide the sidebar"),
    ("/logs", "Switch between the conversation and the logs"),
    ("/theme", "Switch between the dark and the light theme"),
    ("/quit", "Quit; open runs carry on when the session is opened again"),
]

# The TUI's own settings in the workspace: theme and sidebar.
PREFERENCES_FILE = ".tui.json"
# The workspace's folder for the model services' output, one log a service.
MODEL_SERVICES_DIR = "model_services"


class TuiEvents(CallbackHandler):
    """Hands every event to the view state."""

    def __init__(self, state: ViewState) -> None:
        self.state = state
        # Events created before this moment belong to a session no longer shown.
        self.since = 0.0

    async def on_event(self, event: Event) -> None:
        if event.timestamp >= self.since:
            self.state.accept(event)


class LogBuffer(logging.Handler):
    """Keeps recent log records for `/logs`; nothing may write to the terminal under the TUI."""

    def __init__(self, state: ViewState, size: int = 400) -> None:
        super().__init__(level=logging.INFO)
        self.state = state
        self.lines: deque[str] = deque(maxlen=size)
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))
        self.state.dirty = True


class LineStyles(Lexer):
    """One style per transcript line, worked out when the transcript is rendered."""

    def __init__(self) -> None:
        self.styles: list[str] = []

    def lex_document(self, document: Document) -> Any:
        def line(index: int) -> list[tuple[str, str]]:
            token = self.styles[index] if index < len(self.styles) else ""
            return [(f"class:{token}" if token else "", document.lines[index])]

        return line


class WorkspaceApp:
    SIDEBAR_WIDTH = 46

    def __init__(self, app: Application, state: ViewState, events: TuiEvents, logs: LogBuffer) -> None:
        self.app = app
        self.state = state
        self.events = events
        self.logs = logs
        self.workspace = app.workspace
        self.preferences_path = self.workspace / PREFERENCES_FILE
        preferences = _preferences(self.workspace)
        self.sidebar = bool(preferences.get("sidebar", True))
        self.light = bool(preferences.get("light", False))
        self.show_logs = False
        # The node transcript the conversation pane shows, by run and node; None for the main agent's.
        self.viewing: tuple[str, str] | None = None
        self.stopping = False
        self.switching = False
        self.resetting = False
        self.palette_open = False
        self.palette_entries: list[tuple[str, str]] = []
        self.palette_index = 0
        self.palette_title = "Slash commands"
        # A question asked through the palette (`pick`), answered by Enter or Esc.
        self._pick: asyncio.Future[str | None] | None = None
        # One approval question at a time; set while one is open in the palette.
        self._asking = asyncio.Lock()
        self._approving = False
        # The open conversation's simulation, when it has one, and its phase at the last look.
        self.simulation: SimulationProcess | None = None
        self._simulation_phase: SimulationPhase | None = None
        # The model services, for as long as the screen is open; their output goes to the workspace.
        self.model_services = ModelServices(self.workspace / MODEL_SERVICES_DIR)
        self._followed: str | None = None
        self._follow_task: asyncio.Task[None] | None = None
        self._render_cache: dict[int, tuple[Any, list[tuple[str, str]]]] = {}
        self._last_tick = 0.0
        # Commands still running; closing waits for them, so none is cut off half way.
        self._tasks: set[asyncio.Task[Any]] = set()

        self.line_styles = LineStyles()
        self.transcript = CopyTextArea(read_only=True, scrollbar=True, wrap_lines=True, lexer=self.line_styles)
        self.editor = CopyTextArea(height=4, multiline=True, style="class:input", prompt=" › ")
        self.editor.buffer.on_text_changed += lambda _: self.clear_selection()
        self.palette_input = TextArea(height=1, multiline=False, style="class:palette")
        self.palette_input.buffer.on_text_changed += self._palette_changed
        palette = Frame(
            HSplit([self.palette_input, Window(FormattedTextControl(self._palette_text), height=14)]),
            title=lambda: self.palette_title,
        )
        self.side = CopyTextArea(read_only=True, width=self.SIDEBAR_WIDTH, wrap_lines=True)
        self.header = CopyTextArea(read_only=True, height=4, wrap_lines=False, style="class:header")
        self.copy_areas = (self.transcript, self.editor, self.side, self.header)
        for area in self.copy_areas:
            area.focus_after_copy = self.editor.control
        body = VSplit(
            [
                Frame(self.transcript, title=self._pane_title),
                ConditionalContainer(
                    Frame(self.side, title="Run"),
                    filter=Condition(lambda: self.sidebar and self.application.output.get_size().columns >= 100),
                ),
            ]
        )
        root = FloatContainer(
            HSplit(
                [
                    self.header,
                    body,
                    Frame(self.editor, title="Message · Enter send · Alt+Enter newline · / commands"),
                    Window(FormattedTextControl(self._footer), height=1, style="class:footer"),
                ]
            ),
            floats=[Float(content=ConditionalContainer(palette, filter=Condition(lambda: self.palette_open)), width=80, top=4)],
            style="class:background",
        )
        self.application: PromptApplication[int] = PromptApplication(
            layout=Layout(root, focused_element=self.editor),
            key_bindings=self._bindings(),
            style=style(self.light),
            full_screen=True,
            mouse_support=True,
            clipboard=TerminalClipboard(),
            min_redraw_interval=0.03,
        )

    # -- running ----------------------------------------------------------------------------------

    async def run(self, robot: Launch | None = None) -> int:
        """Show the open conversation and start its simulation (from `robot` for a new one) until quit."""
        self.show_session()
        self.app.set_approver(self.approve)
        self.start_robot(robot)
        # Log records go to /logs while the screen is ours; a stream handler would draw over it.
        root = logging.getLogger()
        streams = [handler for handler in root.handlers if isinstance(handler, logging.StreamHandler)]
        for handler in streams:
            root.removeHandler(handler)
        root.addHandler(self.logs)
        level = root.level
        root.setLevel(min(level, logging.INFO) if level else logging.INFO)
        ticker = asyncio.create_task(self._tick())
        services = asyncio.create_task(self._watch_model_services())
        try:
            with patch_stdout(raw=True):
                await self.application.run_async()
        finally:
            root.removeHandler(self.logs)
            root.setLevel(level)
            for handler in streams:
                root.addHandler(handler)
            ticker.cancel()
            services.cancel()
            await asyncio.gather(ticker, services, return_exceptions=True)
            # Nobody is left to answer once the screen is gone.
            self.app.set_approver(None)
            await asyncio.gather(*self._tasks, return_exceptions=True)
            await self._unfollow()
            await self.app.aclose()
            await self.stop_robot()
            # The services go last: the runs that ask them have ended with the application.
            if self.model_services.started:
                print("emerge: stopping the model services…", file=sys.stderr, flush=True)
                await asyncio.to_thread(self.model_services.stop)
        return 0

    def _start(self, work: Any) -> None:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def show_session(self) -> None:
        """Show the application's session from its stored conversation; live events continue it."""
        session = self.app.session
        assert session is not None
        self.state.reset(session.id, session.record.title)
        self.events.since = time.time()
        self.state.workspace = self.workspace.name
        self.state.model = self.app.config.model.name
        self.state.agent_status = self.app.agent.status
        self.state.load_history(session.history.flatten_messages())
        self.viewing = None
        # What the nodes of the current run did before now is in its trace; from now on it comes as events.
        run_id = session.current_run_id
        trace = trace_file(self.app.session_dir, run_id) if run_id is not None else None
        if trace is not None and trace.is_file():
            with trace.open(encoding="utf-8") as lines:
                events = (Event.from_dict(json.loads(line)) for line in lines)
                self.state.replay(event for event in events if event.timestamp < self.events.since)
        self.state.note(f"session {session.id} opened" + (f": {session.record.title}" if session.record.title else ""), "session")
        self._render_cache.clear()

    async def _tick(self) -> None:
        while True:
            await asyncio.sleep(0.05)
            run_id = self.app.session.current_run_id if self.app.session is not None and not self.switching else None
            if run_id != self._followed:
                await self._unfollow()
                self._follow(run_id)
            simulation = self.simulation
            if simulation is not None:
                # Say when it is up, its first snapshot out; a process that ends before that never started: say so,
                # and where to look.
                phase = simulation.status.phase
                if self._simulation_phase == "starting" and phase == "running":
                    self.state.note(
                        f"the simulation is up at tick {simulation.tick}; its bodies: {', '.join(body_names(self.app.session_dir))}",
                        "robot",
                    )
                elif self._simulation_phase == "starting" and phase == "exited":
                    self.state.note(
                        "the simulation failed to start: its process ended before the first snapshot. Why is near "
                        f"the end of its log, in the last Traceback or 'robot:' line: {self._log_path()}",
                        "error",
                    )
                self._simulation_phase = phase
            now = time.monotonic()
            if self.state.dirty or now - self._last_tick >= 1.0:
                self._last_tick = now
                self.refresh()

    def _follow(self, run_id: str | None) -> None:
        """Keep the sidebar on the current run through a `values` stream subscription."""
        self._followed = run_id
        self.state.run_id = run_id
        self.state.nodes.clear()
        if run_id is None:
            return
        run = self._run()
        self.state.run_status = run.status if run else "ended"
        try:
            subscription = self.app.runtime.stream(run_id, ["values"])
        except RuntimeControlError:
            return

        async def follow() -> None:
            async with subscription:
                async for event in subscription:
                    if event.type == VALUES_EVENT:
                        self.state.accept_values(run_id, event.payload)

        self._follow_task = asyncio.create_task(follow(), name=f"tui-values:{run_id}")

    async def _unfollow(self) -> None:
        if self._follow_task is not None:
            self._follow_task.cancel()
            await asyncio.gather(self._follow_task, return_exceptions=True)
            self._follow_task = None
        self._followed = None

    def _run(self) -> Any:
        run_id = self.state.run_id
        return next((run for run in self.app.runtime.runs() if run.run_id == run_id), None)

    @property
    def busy(self) -> bool:
        run = self._run()
        return self.app.agent.status == "working" or (run is not None and run.status in ("running", "paused"))

    # -- keys ------------------------------------------------------------------------------------------

    def _bindings(self) -> KeyBindings:
        keys = KeyBindings()

        @keys.add("enter")
        def submit(event: Any) -> None:
            if self.palette_open and self._pick is not None:
                choices = self._choices()
                if choices:
                    self._answer(choices[self.palette_index % len(choices)][0])
                return
            if self.palette_open:
                typed = self.palette_input.text.strip()
                if " " in typed and typed.split(" ", 1)[0] in {command for command, _ in COMMANDS}:
                    # A command with an argument, e.g. "/pause camera": run it as typed.
                    self.close_palette()
                    self.command(typed)
                    return
                choices = self._choices()
                if choices:
                    command = choices[self.palette_index % len(choices)][0]
                    self.close_palette()
                    self.command(command)
                return
            text = self.editor.text.strip()
            if not text:
                return
            self.editor.text = ""
            if text.startswith("/"):
                self.command(text)
            elif self.switching:
                self.editor.text = text
                self.state.note("switching sessions; the draft is kept")
            else:
                self.state.user_typed(text)
                self._start(self._submit(text))

        @keys.add("/", filter=Condition(lambda: not self.palette_open))
        def slash(event: Any) -> None:
            if event.current_buffer is self.editor.buffer and not self.editor.text:
                self.open_palette(COMMANDS, "Slash commands", query="/")
            else:
                event.current_buffer.insert_text("/")

        @keys.add("s-tab")
        def permissions(event: Any) -> None:
            if self.app.agent is not None:
                self.set_permission_mode("full" if self.app.agent.permission_mode == "ask" else "ask")

        @keys.add("escape", "enter")
        @keys.add("c-j")
        def newline(event: Any) -> None:
            if not self.palette_open:
                self.editor.buffer.insert_text("\n")

        @keys.add("up", filter=Condition(lambda: self.palette_open))
        def up(event: Any) -> None:
            self.palette_index -= 1

        @keys.add("down", filter=Condition(lambda: self.palette_open))
        def down(event: Any) -> None:
            self.palette_index += 1

        @keys.add("pageup", filter=Condition(lambda: not self.palette_open))
        @keys.add("pagedown", filter=Condition(lambda: not self.palette_open))
        def scroll(event: Any) -> None:
            focused = event.app.layout.current_control
            self.transcript.buffer.exit_selection()
            event.app.layout.focus(self.transcript)
            (scroll_page_up if event.key_sequence[0].key == "pageup" else scroll_page_down)(event)
            event.app.layout.focus(focused)

        @keys.add("escape")
        def escape(event: Any) -> None:
            if self._pick is not None:
                self._answer(None)
            elif self.palette_open:
                self.close_palette()
            self.clear_selection()
            self.application.layout.focus(self.editor)

        @keys.add("c-c")
        def control_c(event: Any) -> None:
            if any(area.copy_selection() for area in self.copy_areas):
                return
            if self._pick is not None:
                self._answer(None)
            elif self.palette_open:
                self.close_palette()
            elif self.stopping:
                self.state.note("still stopping; it quits once the stop is confirmed (/quit leaves at once)")
            elif not self.busy:
                self.application.exit(result=0)
            else:
                self.stopping = True
                self._start(self._stop_and_quit())

        return keys

    # -- commands ----------------------------------------------------------------------------------------

    def command(self, text: str) -> None:
        name, _, arg = text.strip().partition(" ")
        arg = arg.strip()
        background = {
            "/stop": lambda: self._control("stop", arg or None),
            "/pause": lambda: self._control("pause", arg or None),
            "/resume": lambda: self._control("resume", arg or None),
            "/interrupt": lambda: self._control("interrupt", None),
            "/graph": self._show_graph,
            "/status": self._show_status,
            "/runs": self._show_runs,
            "/new": self._new,
            "/open": lambda: self._switch(arg),
            "/reset": self._reset,
            "/view": lambda: self._view(arg),
        }
        if name in background:
            if name in ("/new", "/open", "/reset") and (self.switching or self.resetting):
                self.state.note("already switching sessions" if self.switching else "already resetting the robot")
            else:
                self._start(background[name]())
        elif name == "/permissions":
            self._start(self._choose_permissions())
        elif name == "/nodes":
            self._show_nodes()
        elif name == "/sessions":
            self._start(self._open_sessions())
        elif name in ("/commands", "/help"):
            self.open_palette(COMMANDS, "Slash commands", query="/")
        elif name == "/sidebar":
            self.sidebar = not self.sidebar
            self._save_preferences()
        elif name == "/logs":
            self.show_logs = not self.show_logs
        elif name == "/theme":
            self.light = not self.light
            self.application.style = style(self.light)
            self._save_preferences()
        elif name == "/quit":
            self.application.exit(result=0)
        else:
            self.state.note(f"unknown command {name}; press / at an empty prompt for the list")
        self.state.dirty = True

    async def _submit(self, text: str) -> None:
        session = self.app.session
        if session is not None and not session.record.title and not self.state.session_title:
            title = " ".join(text.split())[:60]
            self.state.session_title = title
            await self.app.storage.update_session(title=title)
        await self.app.agent.submit(text)

    async def _control(self, action: str, node_id: str | None) -> None:
        result = await self.app.agent.control(action, node_id)  # type: ignore[arg-type]
        if not result.done:
            self.state.note(f"{action}: {result.text}")

    async def _stop_and_quit(self) -> None:
        self.state.note("stopping: the main agent's turn and the run; quitting once both have stopped…")
        if self.app.agent.status == "working":
            await self.app.agent.control("interrupt")
        run = self._run()
        if run is not None and run.status not in ENDED_STATUSES:
            await self.app.agent.control("stop")
        self.application.exit(result=0)

    async def _new(self) -> None:
        try:
            launch = await choose_robot(self.pick)
        except Cancelled:
            self.state.note("no new conversation")
            return
        await self._switch(None, launch)

    async def _switch(self, session_id: str | None, launch: Launch | None = None) -> None:
        """Open `session_id`, or a new conversation with the robot `launch`; its simulation starts after."""
        self.switching = True
        self.state.note("closing this conversation…")
        self.refresh()
        try:
            await self.stop_robot()
            await self._unfollow()
            await self.app.switch_session(session_id)
        except Exception as e:
            self.state.note(f"could not switch conversations: {e}", "error")
            return
        finally:
            self.switching = False
        self.show_session()
        self.start_robot(launch)

    # -- the robot -----------------------------------------------------------------------------------------

    def start_robot(self, launch: Launch | None = None) -> None:
        """Start the open conversation's simulation. Given `launch`, it is recorded first and the simulation starts
        over in its scene; else the conversation's recorded one carries on where it was, and a conversation that has
        none gets no simulation."""
        folder = self.app.session_dir
        if launch is not None:
            record_launch(folder, launch)
        elif (launch := read_launch(folder)) is None:
            return
        self.simulation = SimulationProcess(folder, launch)
        # Not looked at: a process that has already ended by `_tick`'s first look is reported as a failed start too.
        self._simulation_phase = "starting"
        self.state.note(f"starting the simulation ({launch.driver}); its output goes to {self._log_path()}", "robot")

    def _log_path(self) -> str:
        return (self.app.session_dir / "robot" / "simulation.log").relative_to(self.workspace).as_posix()

    async def stop_robot(self) -> None:
        simulation, self.simulation = self.simulation, None
        if simulation is None or simulation.status.phase == "exited":
            return
        if self.application.is_running:
            self.state.note("stopping the simulation…", "warn")
            self.refresh()
        else:
            # The screen is gone (quitting) and closing a simulator can take a while.
            print("emerge: stopping the simulation…", file=sys.stderr, flush=True)
        await asyncio.to_thread(simulation.stop)

    # -- the model services --------------------------------------------------------------------------

    async def _watch_model_services(self) -> None:
        """Start the model services, then say in the transcript as each one is ready, fails or goes down."""
        services = self.model_services
        await services.start()
        if services.started:
            self.state.note(
                f"starting the model services {', '.join(services.started)}; their output goes to {MODEL_SERVICES_DIR}/",
                "services",
            )
        shown: dict[str, ServiceStatus] = {}
        while True:
            for name, status in (await services.statuses()).items():
                if status == shown.get(name):
                    continue
                shown[name] = status
                log = services.started.get(name)
                where = f"; its output is in {log.relative_to(self.workspace).as_posix()}" if log is not None else ""
                if status.phase == "ready":
                    self.state.note(f"model service {name} is ready", "services")
                elif status.phase in ("failed", "exited"):
                    self.state.note(f"model service {name} {status.phase}: {status.detail}{where}", "error")
            await asyncio.sleep(1.0)

    async def _reset(self) -> None:
        """Start the robot's world over: stop the simulation, record its launch again, start it. Works as well
        when the simulation has ended by itself (e.g. its episode was over)."""
        self.resetting = True
        try:
            launch = read_launch(self.app.session_dir)
            if launch is None:
                self.state.note("this conversation has no robot to reset")
                return
            self.state.note("resetting the robot: its simulation starts over from the scene this conversation began in", "robot")
            # Stopped before the launch is recorded again: a simulation still running saves its scene after every tick.
            await self.stop_robot()
            self.start_robot(launch)
        except Exception as e:
            self.state.note(f"could not reset the robot: {e}", "error")
        finally:
            self.resetting = False

    # -- permissions --------------------------------------------------------------------------------------

    def set_permission_mode(self, mode: PermissionMode) -> None:
        """Switch the conversation's permission mode; a call waiting for approval is allowed by `full`."""
        if self.switching or self.app.agent is None:
            self.state.note("switching sessions; switch the permissions once it is open")
            return
        self.app.agent.set_permission_mode(mode)
        if mode == "full" and self._approving:
            self._answer("once")
        self.state.note(PERMISSION_NOTES[mode], "warn" if mode == "full" else "session")
        self.state.dirty = True

    async def _choose_permissions(self) -> None:
        current = self.app.agent.permission_mode
        options = [(mode, PERMISSION_LABELS[mode] + ("  (now)" if mode == current else "")) for mode in PERMISSION_MODES]
        choice = await self.pick("Permissions", options)
        if choice is not None and choice != current:
            self.set_permission_mode(choice)  # type: ignore[arg-type]

    async def approve(self, request: ApprovalRequest) -> Decision:
        """Ask the user whether one call may run; the main agent's call waits for the answer, nothing else does."""
        async with self._asking:
            self.state.note(f"the main agent asks to run {request.tool}:\n{request.text}", "warn")
            self._approving = True
            try:
                choice = await self.pick(
                    f"Allow {request.tool}?",
                    [
                        ("once", "Allow this time"),
                        ("always", f"Allow {request.tool} for the rest of this conversation"),
                        ("deny", "Deny"),
                    ],
                )
            except asyncio.CancelledError:
                # The turn ended while asking (interrupted, the session closing): take the question away.
                self.close_palette()
                raise
            finally:
                self._approving = False
        decision: Decision = "once" if choice == "once" else "always" if choice == "always" else "deny"
        self.state.note(APPROVAL_NOTES[decision].format(tool=request.tool), "warn" if decision == "deny" else "session")
        self.state.dirty = True
        return decision

    async def pick(self, title: str, options: list[Option]) -> str | None:
        """Ask in the palette: the chosen option's key, or None on Esc."""
        self._pick = asyncio.get_running_loop().create_future()
        self.open_palette(options, f"{title} · Enter selects · Esc backs out", query="")
        try:
            return await self._pick
        finally:
            self._pick = None

    def _answer(self, key: str | None) -> None:
        if self._pick is not None and not self._pick.done():
            self._pick.set_result(key)
        self.close_palette()

    async def _open_sessions(self) -> None:
        entries: list[tuple[str, str]] = []
        for summary in await list_sessions(self.workspace, limit=50):
            record, runs = summary.session, summary.runs
            flags = []
            if record.status == "turn_open":
                flags.append("turn unfinished")
            open_runs = [run for run in runs if run.status in ("running", "idle", "paused", "closed")]
            if open_runs:
                flags.append(f"{len(open_runs)} run(s) open")
            current = " [current]" if self.app.session and record.id == self.app.session.id else ""
            when = time.strftime("%m-%d %H:%M", time.localtime(record.updated_at))
            title = record.title or "(untitled)"
            entries.append((f"/open {record.id}", f"{when}  {title[:36]}{current}{'  · ' + ', '.join(flags) if flags else ''}"))
        if not entries:
            self.state.note("no sessions in this workspace yet")
            return
        self.open_palette(entries, "Sessions · Enter opens", query="")

    async def _show_graph(self) -> None:
        run_id = self.state.run_id
        if run_id is None:
            self.state.note("no run yet: ask the main agent to start one")
            return
        try:
            report = await self.app.runtime.status(run_id)
        except RuntimeControlError as e:
            self.state.note(str(e))
            return
        states = {node.node_id: node.state for node in report.nodes}
        outcomes = {node.node_id: node.outcome for node in report.nodes if node.outcome}
        lines = [to_text(self.app.runtime.graph(run_id), states, outcomes)]
        status = report.graph_file
        path = Path(status.path).relative_to(self.workspace).as_posix()
        if not status.has_changes:
            lines.append(f"graph file {path}: same as graph version {status.current_version}")
        else:
            lines.append(f"graph file {path}: UNCOMMITTED EDITS{' (written from an older version)' if status.stale else ''}")
            if status.error:
                lines.append(f"  cannot be read as a graph: {status.error}")
            elif status.diff is not None:
                diff = status.diff
                for label, items in (
                    ("added", diff.nodes.added),
                    ("removed", diff.nodes.removed),
                    ("modified", [f"{m.node} ({', '.join(m.fields)})" for m in diff.nodes.modified]),
                    ("new instance", [r.node for r in diff.nodes.replaced]),
                    ("connected", [f"{c.node} – {c.peer}" for c in diff.connections.added]),
                    ("disconnected", [f"{c.node} – {c.peer}" for c in diff.connections.removed]),
                ):
                    if items:
                        lines.append(f"  {label}: {', '.join(items)}")
        self.state.note("\n".join(lines))

    async def _show_status(self) -> None:
        run_id = self.state.run_id
        if run_id is None:
            self.state.note("no run yet")
            return
        try:
            report = await self.app.runtime.status(run_id)
        except RuntimeControlError as e:
            self.state.note(str(e))
            return
        run = report.run
        lines = [f"run {run.run_id}: {run.status}{' (whole run paused)' if run.paused else ''}, graph version {run.graph_version}"]
        for node in report.nodes:
            detail = f" {node.outcome}" + (f" ({node.reason})" if node.reason else "") if node.outcome else ""
            error = f" error: {node.error}" if node.error else ""
            mark = " ⚠ acts on environment" if node.acts_on_environment else ""
            lines.append(f"  {node.node_id} ({node.type}): {node.state}{detail}{error}{mark}")
        for ask in report.pending_asks:
            lines.append(f"  question {ask.id} from {ask.node_id}: {ask.question}")
        self.state.note("\n".join(lines))

    async def _show_runs(self) -> None:
        session = self.app.session
        if session is None:
            return
        runs = await self.app.storage.runs()
        if not runs:
            self.state.note("no runs in this session yet")
            return
        lines = []
        for run in runs:
            directory = run_dir(self.app.session_dir, run.id).relative_to(self.workspace).as_posix()
            current = " [current]" if run.id == session.current_run_id else ""
            lines.append(f"run {run.id}: {run.status}{current} · {directory}/ (trace.jsonl, graph.json)")
            graph = await self.app.storage.load_graph(run.id)
            for spec in graph.nodes if graph is not None else ():
                # Every instance's folder: what a replaced or rerun instance wrote stays where it was.
                folders = sorted(node_dir(self.app.session_dir, run.id, spec.id, spec.instance_id).parent.glob("*/"))
                for folder in folders:
                    current = " [current]" if folder.name == spec.instance_id else ""
                    lines.append(f"  {spec.id}: {folder.relative_to(self.workspace).as_posix()}/{current}")
        self.state.note("\n".join(lines))

    def _show_nodes(self) -> None:
        lines = []
        for entry in self.app.registry.catalog():
            mark = " ⚠ acts on environment" if entry.acts_on_environment else ""
            version = f" (generated v{entry.version})" if entry.version else ""
            lines.append(f"{entry.name}{version}{mark}: {entry.description}  · outcomes: {', '.join(entry.outcomes)}")
        self.state.note("\n".join(lines))

    async def _view(self, node_id: str) -> None:
        """Show a node's transcript of the current run in the conversation pane, or the main agent's again
        (`main_agent`); without a node, pick one."""
        options = [(MAIN_AGENT_ID, "the main agent")] + [
            (node, f"{node} ({self.state.node_types.get(node, '?')}) · {view.get('state', 'pending')}")
            for node, view in self.state.nodes.items()
        ]
        choice = node_id or await self.pick("Show", options)
        if choice is None:
            return
        if choice == MAIN_AGENT_ID:
            self.viewing = None
        elif self.state.run_id is not None and choice in self.state.nodes:
            self.viewing = (self.state.run_id, choice)
        else:
            self.state.note(f"no node {choice!r} in the current run; /view lists them")
        self.state.dirty = True

    def _save_preferences(self) -> None:
        try:
            self.preferences_path.write_text(json.dumps({"light": self.light, "sidebar": self.sidebar}), encoding="utf-8")
        except OSError:
            pass

    # -- palette ------------------------------------------------------------------------------------------

    def _palette_changed(self, _buffer: Any) -> None:
        self.palette_index = 0

    def _choices(self) -> list[tuple[str, str]]:
        query = self.palette_input.text.strip().lower()
        return [entry for entry in self.palette_entries if query in " ".join(entry).lower()]

    def _palette_text(self) -> list[tuple[str, str]]:
        choices = self._choices()
        if not choices:
            return [("class:palette", " nothing matches")]
        selected = self.palette_index % len(choices)
        start = max(0, selected - 11)
        commands = self.palette_title == "Slash commands"
        return [
            (
                "class:selected" if index == selected else "class:palette",
                f" {'›' if index == selected else ' '} " + (f"{command:<12} {title}" if commands else title) + "\n",
            )
            for index, (command, title) in enumerate(choices[start : start + 14], start)
        ]

    def open_palette(self, entries: list[tuple[str, str]], title: str, *, query: str) -> None:
        self.clear_selection()
        self.palette_entries = entries
        self.palette_title = title
        self.palette_index = 0
        self.palette_open = True
        self.palette_input.text = query
        self.palette_input.buffer.cursor_position = len(query)
        self.application.layout.focus(self.palette_input)

    def close_palette(self) -> None:
        self.palette_open = False
        self.application.layout.focus(self.editor)

    def clear_selection(self) -> None:
        for area in self.copy_areas:
            area.buffer.exit_selection()

    # -- drawing --------------------------------------------------------------------------------------------

    def refresh(self) -> None:
        if self.show_logs:
            lines = [(line, "system") for line in self.logs.lines] or [("no log lines yet", "system")]
        else:
            lines = self.render_transcript(self._shown())
        content = "\n".join(text for text, _ in lines)
        self.line_styles.styles = [token for _, token in lines]
        at_end = self.transcript.buffer.cursor_position >= len(self.transcript.text)
        cursor = len(content) if at_end else min(self.transcript.buffer.cursor_position, len(content))
        if self.transcript.buffer.selection_state is None:
            self.transcript.buffer.set_document(Document(content, cursor), bypass_readonly=True)
        self.side.set_formatted_text(self._sidebar())
        self.header.set_formatted_text(self._header())
        self.state.dirty = False
        self.application.invalidate()

    def render_transcript(self, transcript: Transcript) -> list[tuple[str, str]]:
        width = max(30, self.application.output.get_size().columns - (self.SIDEBAR_WIDTH + 6 if self.sidebar else 8))
        lines: list[tuple[str, str]] = []
        for entry in transcript.entries:
            # A tool's result is shown under its call.
            if entry["role"] == "result":
                continue
            result = transcript.results.get(entry["call_id"]) if entry["role"] == "call" else None
            block = self._render(entry, width, transcript.speaker, result)
            if block:
                if lines:
                    lines.append(("", ""))
                lines.extend(block)
        if lines:
            return lines
        if transcript is not self.state.main:
            return [(f"Nothing from node {transcript.speaker} yet.", "system")]
        return [
            ("E M E R G E", "assistant"),
            ("", ""),
            ("Tell the main agent what to do, or press / for commands.", "system"),
        ]

    def _render(
        self, entry: dict[str, Any], width: int, speaker: str, result: dict[str, Any] | None
    ) -> list[tuple[str, str]]:
        """The lines of one entry; `result` is a tool call's result, once it is back."""
        role = entry["role"]
        key = id(entry)
        signature = (width, speaker, json.dumps([entry, result], ensure_ascii=False, default=str, sort_keys=True))
        cached = self._render_cache.get(key)
        if cached is not None and cached[0] == signature:
            return cached[1]
        lines: list[tuple[str, str]]
        if role == "user":
            lines = [("YOU" + (" · queued, the agent reads it at its next step" if entry.get("queued") else ""), "user")]
            lines += [(line, "") for line in entry["text"].splitlines()]
        elif role == "assistant":
            body = entry["text"] if entry.get("streaming") else _markdown(entry["text"], width)
            lines = [(speaker, "assistant")] + [(line, "") for line in body.splitlines()]
        elif role == "thinking":
            text = entry["text"].strip()
            if not entry.get("streaming"):
                first = text.splitlines()[0] if text else ""
                text = (first[: width - 20] + " …") if first else "…"
            lines = [("  thinking", "thinking")] + [("  " + line, "thinking") for line in text.splitlines()]
        elif role == "call":
            lines = _tool_lines(entry, result, width)
        elif role in ("input", "received", "sent"):
            # What reached a node and what it sent stand out from what it did itself.
            token = "sent" if role == "sent" else "received"
            lines = [(entry_heading(entry), token)]
            lines += [("  " + line, f"{token}.body") for line in entry_body(entry).splitlines()]
        elif role == "log":
            token = {"WARNING": "log.warning", "ERROR": "log.error", "CRITICAL": "log.error"}.get(entry["level"], "log")
            lines = [(entry_heading(entry), token)] + [("  " + line, token) for line in entry_body(entry).splitlines()]
        elif role == "state":
            lines = [(entry_heading(entry), f"state.{_state_token(entry['state'])}")]
        elif role == "compacted":
            lines = [(entry_heading(entry), "compacted")]
        elif role == "event":
            lines = [(entry_heading(entry), "event"), ("  " + entry_body(entry), "event")]
        elif role == "notice":
            text_lines = entry["text"].splitlines() or [""]
            lines = [("◆ " + text_lines[0], "notice")] + [("  " + line, "notice") for line in text_lines[1:]]
        elif role == "fork":
            lines = [(f"  ? node {entry.get('node')} asks: {entry.get('question')}", "fork")]
            answer = entry.get("answer")
            lines.append((f"    → {answer}" if answer is not None else "    → answering on the side…", "fork"))
        elif role == "node":
            state = entry["state"]
            if state == "running":
                text = f"▶ {entry['node']} started"
            else:
                detail = entry["outcome"] or entry["error"]
                text = f"{STATE_MARKS[state]} {entry['node']} {state}" + (f": {detail}" if detail else "")
                text += f" · {entry['reason']}" if entry["reason"] else ""
            lines = [(text, f"state.{_state_token(state)}")]
        else:
            text_lines = str(entry["text"]).splitlines() or [""]
            kind = entry.get("kind")
            token = f"system.{kind}" if kind else "system"
            lines = [("· " + text_lines[0], token)] + [("  " + line, token) for line in text_lines[1:]]
        self._render_cache[key] = (signature, lines)
        return lines

    def _shown(self) -> Transcript:
        """The transcript the conversation pane shows: the main agent's, or the node's /view chose."""
        return self.state.main if self.viewing is None else self.state.node_transcript(*self.viewing)

    def _pane_title(self) -> str:
        if self.show_logs:
            return "Logs"
        return "Conversation" if self.viewing is None else f"Node {self.viewing[1]} · /view main_agent to come back"

    def _header(self) -> list[tuple[str, str]]:
        columns = self.application.output.get_size().columns
        status = self.state.agent_status
        if self.switching:
            status = "switching sessions"
        elif self.stopping:
            status = "stopping"
        meta = f"{self.state.workspace}  ·  {self.state.model}  ·  {status}"
        if columns < 64:
            return [("class:brand.name", "  EmergePolicy\n"), ("class:brand.meta", f"  {meta}")]
        logo = "\n".join("  " + line for line in BRAND)
        return [("class:brand.logo", logo + "\n"), ("class:brand.name", "  EmergePolicy"), ("class:brand.meta", f"  /  {meta}")]

    def _footer(self) -> str:
        clipboard = self.application.clipboard
        if isinstance(clipboard, TerminalClipboard) and time.monotonic() < clipboard.notice_until:
            return f" {clipboard.notice} · Esc clears the selection"
        usage = self._shown().usage
        seconds = self.state.turn_seconds if self.state.turn_started is None else time.monotonic() - self.state.turn_started
        cached = f" ({usage['cached']} cached)" if usage["cached"] else ""
        return f" / commands  ·  Shift+Tab permissions  ·  drag to copy  ·  Ctrl+C copy/stop/quit  ·  {usage['total']} tokens{cached}  ·  turn {seconds:.1f}s"

    def _sidebar(self) -> list[tuple[str, str]]:
        fragments: list[tuple[str, str]] = []

        def row(*parts: tuple[str, str]) -> None:
            for token, text in parts:
                fragments.append(("class:" + token if token else "", text))
            fragments.append(("", "\n"))

        def section(title: str) -> None:
            if fragments:
                row(("sidebar", ""))
            row(("sidebar.section", "◆ " + title))

        state = self.state
        section("SESSION")
        row(("sidebar.value", state.session_title or state.session_id[:12]))
        row(("sidebar.label", "agent  "), ("sidebar.value", state.agent_status))
        if self.app.agent is not None:
            full = self.app.agent.permission_mode == "full"
            row(("sidebar.label", "access "), ("state.failed", "full: runs without asking") if full else ("sidebar.value", "ask"))
        section("ROBOT")
        simulation = self.simulation
        if simulation is None:
            row(("sidebar.label", "no simulation"))
        else:
            simulation_status = simulation.status
            phase = simulation_status.phase
            token = "running" if phase == "running" else "pending" if phase == "starting" else "failed"
            shown = f"exited ({simulation_status.exit_code})" if phase == "exited" else phase
            tick = simulation.tick
            row(("sidebar.value", simulation.launch.driver), ("sidebar.label", "  " + _config_text(simulation.launch.config)))
            row((f"state.{token}", shown), ("sidebar.label", f"  · tick {tick}" if tick is not None else ""))
            if phase == "exited":
                row(("sidebar.path", self._log_path()))
        section("RUN")
        if state.run_id is None:
            row(("sidebar.label", "no run yet"))
        else:
            run = self._run()
            status = run.status if run is not None else state.run_status or "ended"
            row(("sidebar.label", "id      "), ("sidebar.value", state.run_id[:16]))
            row(("sidebar.label", "status  "), (f"state.{_state_token(status)}", status), ("sidebar.label", f"  · graph v{state.graph_version}"))
            if status == "idle":
                row(("sidebar.warn", "graph idle: every node has ended"))
            elif status == "running":
                row(("sidebar.label", "nodes are running"))
            section("NODES")
            if not state.nodes:
                row(("sidebar.label", "no nodes yet"))
            for node_id, view in state.nodes.items():
                node_state = str(view.get("state", "pending"))
                entry = self.app.registry.find_entry(state.node_types.get(node_id, ""))
                acts_on_environment = entry is not None and entry.acts_on_environment
                detail = view.get("outcome") or (view.get("error") or "")[:40] if node_state in ENDED else ""
                row(
                    (f"state.{_state_token(node_state)}", f"{STATE_MARKS.get(node_state, '?')} "),
                    ("acts_on_environment" if acts_on_environment else "sidebar.value", node_id + (" ⚠" if acts_on_environment else "")),
                    ("sidebar.label", f"  {node_state}"),
                    (f"state.{_state_token(node_state)}", f" {detail}" if detail else ""),
                )
            if state.asks:
                section("NODE QUESTIONS")
                for node_id, question in state.asks.values():
                    row(("fork", f"{node_id}: {question[:80]}"))
            if state.recent:
                section("RECENT")
                for line in list(state.recent)[-6:]:
                    row(("sidebar", line[: self.SIDEBAR_WIDTH * 2]))
            section("ARTIFACTS")
            directory = run_dir(self.app.session_dir, state.run_id).relative_to(self.workspace)
            row(("sidebar.path", directory.as_posix() + "/"))
        return fragments


def _config_text(config: dict[str, Any]) -> str:
    return " · ".join(str(value) for value in config.values())


def _state_token(state: str) -> str:
    if state in ("running", "paused", "pending", "finished", "failed", "stopped", "skipped"):
        return state
    return {"idle": "finished", "starting": "running", "stopping": "paused"}.get(state, "other")


def _markdown(text: str, width: int) -> str:
    stream = io.StringIO()
    Console(file=stream, width=width, color_system=None).print(Markdown(text))
    return stream.getvalue().rstrip()


def _tool_lines(call: dict[str, Any], result: dict[str, Any] | None, width: int) -> list[tuple[str, str]]:
    """A tool call, and under it the first line of its result and the images it handed the model, once it is back."""
    name, arguments = call["tool"], call["arguments"]
    failed = result is not None and result["is_error"]
    status = "…" if result is None else "error" if failed else "done"
    content = "" if result is None else result["content"]
    lines: list[tuple[str, str]] = []
    if name == "edit_file":
        lines.append((f"  ↳ edit_file {arguments.get('path')} · {status}", "tool"))
        before = str(arguments.get("old_text", "")).splitlines()
        after = str(arguments.get("new_text", "")).splitlines()
        for line in difflib.unified_diff(before, after, lineterm="", n=1):
            if line.startswith(("---", "+++", "@@")):
                continue
            token = "diff.add" if line.startswith("+") else "diff.remove" if line.startswith("-") else "tool"
            lines.append(("    " + line[: width - 6], token))
    elif name == "read_file":
        span = ""
        if arguments.get("offset") or arguments.get("limit"):
            span = f" (from line {arguments.get('offset') or 1}" + (f", {arguments['limit']} lines)" if arguments.get("limit") else ")")
        lines.append((f"  ↳ read_file {arguments.get('path')}{span} · {status}", "tool"))
    elif name == "write_file":
        count = len(str(arguments.get("content", "")).splitlines())
        lines.append((f"  ↳ write_file {arguments.get('path')} ({count} lines) · {status}", "tool"))
    elif name == "commit_graph":
        dry = " (dry run)" if arguments.get("dry_run") else ""
        lines.append((f"  ↳ commit_graph{dry} · {status}", "tool"))
        lines += [("    " + line, "tool") for line in content.splitlines()]
    else:
        shown = json.dumps(arguments, ensure_ascii=False)
        shown = shown if len(shown) <= 100 else shown[:97] + "..."
        lines.append((f"  ↳ {name}" + (f" {shown}" if arguments else "") + f" · {status}", "tool"))
    if content and name not in ("commit_graph",) and (failed or name not in ("edit_file", "write_file")):
        first = content.strip().splitlines()[0] if content.strip() else ""
        if first:
            lines.append(("    " + (first if len(first) <= width - 6 else first[: width - 9] + "..."), "tool"))
    if result is not None and result["images"]:
        lines.append(("    images: " + ", ".join(result["images"]), "tool"))
    return lines


async def run_tui(workspace: Path, session_id: str | None) -> int:
    """Open the workspace in the TUI: `session_id` carried on, or a new conversation.

    Before the screen is taken over: the workspace is set up when it needs a model provider, and a new
    conversation's robot is chosen. Start-up errors (`StartupError`) are raised before then too, so they
    print plainly. Backing out of a question quits.
    """
    workspace = Path(workspace).expanduser().resolve()
    light = bool(_preferences(workspace).get("light", False))
    try:
        if not await prepare_workspace(workspace, light=light):
            return 1
        robot = await choose_robot(ask_choice(light)) if session_id is None else None
    except Cancelled:
        return 1
    state = ViewState()
    events = TuiEvents(state)
    logs = LogBuffer(state)
    # Start-up already logs (node modules, the model check); keep it for /logs, off the terminal.
    logging.getLogger().addHandler(logs)
    logging.getLogger().setLevel(logging.INFO)
    print(f"emerge: opening {workspace} …", file=sys.stderr, flush=True)
    app = await Application.create(workspace, session_id=session_id, new_session=session_id is None, handlers=(events,))
    return await WorkspaceApp(app, state, events, logs).run(robot)


def _preferences(workspace: Path) -> dict[str, Any]:
    try:
        preferences = json.loads((workspace / PREFERENCES_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return preferences if isinstance(preferences, dict) else {}
