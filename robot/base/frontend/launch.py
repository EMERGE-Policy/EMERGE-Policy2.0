"""How a conversation's simulation is started, kept in its robot folder so it can be started again.

    robot/launch.json   {"driver": "robodojo", "config": {"task": "stack_bowls", "layout_id": 0}}

The driver's config names everything the world starts as, the scene included (for RoboDojo, the task and
one of its layouts): a driver started on it stands in that scene. Starting again carries on from the scene
the simulation saved, robot/scene. Recording a launch starts the conversation over: the saved scene is
dropped, so the next start begins from the launch's own scene.

Resetting a conversation's simulation is starting it over: stop it, record its launch again, start it. A
simulator cannot do it in its own process (Isaac Sim's close releases its framework for good), so it is a
front end's work. `SimulationProcess` runs the recorded launch as a process of its own
(`python -m robot --session <conversation>`), for a front end that owns the simulation's lifetime. The front end
hands it the launch it has just recorded or read, so the record is read once on its side; the process reads it
itself, as the command line does.
"""

from __future__ import annotations

import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from robot.base.errors import RobotError
from robot.base.protocol.fileio import read_json, write_json
from robot.base.protocol.paths import launch_path, log_path, robot_dir, scene_path, status_path


@dataclass(frozen=True)
class Launch:
    """Which driver serves the conversation, and what it is constructed with."""

    driver: str
    config: dict[str, Any] = field(default_factory=dict)


def record_launch(session_dir: Path, launch: Launch) -> None:
    """Make `launch` the conversation's simulation, starting over: its next start begins from the launch's scene.

    Recording the launch the conversation already has resets it. Stop its simulation first: one still
    running saves its scene again after every tick.
    """
    folder = robot_dir(session_dir)
    scene_path(folder).unlink(missing_ok=True)
    write_json(launch_path(folder), {"driver": launch.driver, "config": launch.config})


def read_launch(session_dir: Path) -> Launch | None:
    """The conversation's recorded launch; None when it has never had a simulation."""
    record = read_json(launch_path(robot_dir(session_dir)))
    if record is None:
        return None
    if not isinstance(record, dict) or not isinstance(record.get("driver"), str) or not isinstance(record.get("config", {}), dict):
        raise RobotError(f"{launch_path(robot_dir(session_dir))} is not a launch record")
    return Launch(record["driver"], record.get("config", {}))


# How far a simulation process has come: started, its first snapshot out since, or ended.
SimulationPhase = Literal["starting", "running", "exited"]


@dataclass(frozen=True, slots=True)
class SimulationStatus:
    """How a simulation process stands, at one look."""

    phase: SimulationPhase
    # The process's exit code once it has exited; None before.
    exit_code: int | None = None


class SimulationProcess:
    """The recorded simulation of one conversation, running as a process of its own.

    `launch` is the conversation's recorded launch, which the process reads for itself: it is what the front end
    shows, not what the process is started with. The process is the object's own: a front end sees how it stands
    through `status` and `tick`, and ends it with `stop()`.

    Its output goes to robot/simulation.log; it inherits this process's environment (CUDA_VISIBLE_DEVICES
    included). `stop()` asks it to stop as Ctrl+C would, so it fails what is unfinished and closes the
    simulator, and waits for it.
    """

    def __init__(self, session_dir: Path, launch: Launch) -> None:
        self.session_dir = Path(session_dir).resolve()
        self.launch = launch
        self._folder = robot_dir(self.session_dir)
        self._started_at = time.time()
        with log_path(self._folder).open("ab") as log:
            self._process = subprocess.Popen(
                [sys.executable, "-m", "robot", "--session", str(self.session_dir)],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                # Its own process group: a Ctrl+C at the terminal is the front end's to handle.
                start_new_session=True,
            )

    @property
    def status(self) -> SimulationStatus:
        """"starting" until its first snapshot is out, then "running"; "exited", with its exit code, once it ends.

        Running means status.json written since this start; only its time is looked at, the file is not opened.
        """
        code = self._process.poll()
        if code is not None:
            return SimulationStatus("exited", code)
        published = status_path(self._folder)
        running = published.exists() and published.stat().st_mtime >= self._started_at
        return SimulationStatus("running" if running else "starting")

    @property
    def tick(self) -> int | None:
        """The tick of the latest snapshot, as status.json shows it; None unless the process is running."""
        status = read_json(status_path(self._folder)) if self.status.phase == "running" else None
        return status.get("tick") if isinstance(status, dict) else None

    def stop(self, timeout: float = 60.0) -> int:
        """Stop it the way Ctrl+C does and wait; kill it when it has not ended within `timeout` seconds. Its exit
        code; a process that has already ended is left as it was."""
        if self._process.poll() is None:
            self._process.send_signal(signal.SIGINT)
            try:
                self._process.wait(timeout)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait()
        return self._process.returncode
