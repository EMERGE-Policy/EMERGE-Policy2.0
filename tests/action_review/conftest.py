"""Shared fixtures: a conversation folder with the tabletop simulation running behind it.

The simulation runs `run_simulation` itself, the robot layer's own loop, on a thread of the test's process, so the
files the nodes read are written exactly as Isaac Sim's would be. This folder is put on `sys.path`, so that node
processes, which are spawned and import their node types again, find `scripted`.
"""

from __future__ import annotations

import signal
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from robot import RobotClient  # noqa: E402
from robot.base.protocol.actions import UNFINISHED  # noqa: E402
from robot.base.protocol.paths import history_dir  # noqa: E402
from robot.base.simulation.loop import run_simulation  # noqa: E402
from tabletop import TabletopDriver  # noqa: E402

BODY, ARM = "solo", "arm"


@dataclass
class Simulation:
    """The tabletop simulation behind a conversation folder."""

    session_dir: Path
    driver: TabletopDriver

    def act(self, action_type: str, run: str = "run-1", node: str = "operator", **parameters: Any) -> dict[str, Any]:
        """Send one action as `node` of `run`, holding the arm, and wait for it to end: the action as it ended."""
        robot = RobotClient(self.session_dir, BODY, run=run, node=node)
        robot.hold(ARM)
        robot.send_action({ARM: {"action_type": action_type, "parameters": parameters}})
        deadline = time.monotonic() + 30
        while robot.read_action(ARM)["status"] in UNFINISHED:
            assert time.monotonic() < deadline, "the action did not end in 30 s"
            time.sleep(0.01)
        return robot.read_action(ARM)

    def ticks(self) -> tuple[int, int]:
        """The snapshot before the last execution and the one it ended with, as the action_review node finds them."""
        robot = RobotClient(self.session_dir, BODY)
        after = robot.read_state()["tick"]
        before = max(int(path.name) for path in history_dir(robot.folder).iterdir()
                     if path.name.isdigit() and int(path.name) < after)
        return before, after


@pytest.fixture
def simulation(tmp_path: Path) -> Iterator[Simulation]:
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    driver = TabletopDriver()
    # run_simulation gives Ctrl+C back to Python, which only the main thread may do: done here, before its thread.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    thread = threading.Thread(target=run_simulation, args=(driver, session_dir), kwargs={"save_scene": False},
                              daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not (session_dir / "robot" / BODY / "state.json").exists():
        assert time.monotonic() < deadline, "the simulation did not publish its first snapshot in 30 s"
        time.sleep(0.05)
    yield Simulation(session_dir, driver)
    driver.finished = True
    thread.join(timeout=30)
