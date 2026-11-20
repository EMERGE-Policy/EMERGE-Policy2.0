"""Run the simulation of one conversation.

    python -m robot --session <folder>
        start the simulation recorded for the conversation, carrying on from its saved scene
    python -m robot --session <folder> --driver <name or module:Class> [--config driver.json]
        record a new simulation for it first, starting over from the scene its config names

--session is the conversation folder, sessions/<session>/ in the workspace; the robot files go in its
robot/ folder, the record in robot/launch.json. The config file holds one JSON object, the driver's
constructor arguments, the scene to start from included (RoboDojo: {"task": "stack_bowls", "layout_id": 0}).
Recording the same simulation again is how a conversation is reset by hand. Ctrl+C stops the simulation;
unfinished actions are failed and the simulator is closed.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Any

from robot.base.config import Config
from robot.base.errors import RobotError
from robot.base.frontend.launch import Launch, record_launch, recorded_launch
from robot.base.frontend.registry import load_driver_class
from robot.base.simulation.loop import run_simulation


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m robot", description="Run the simulation of one conversation.")
    parser.add_argument("--session", type=Path, required=True, help="the conversation folder, sessions/<session>/")
    parser.add_argument("--driver", help="record a new simulation, starting over: a registered environment name, or module:Class")
    parser.add_argument("--config", type=Path, help="with --driver: JSON object passed to the driver as keyword arguments, the scene included")
    parser.add_argument("--robot-config", type=Path, help="a config.json to use instead of the environment's own (e.g. robot/robodojo/config.json)")
    args = parser.parse_args(argv)
    if args.config is not None and args.driver is None:
        parser.error("--config goes with --driver")
    try:
        if args.driver is not None:
            load_driver_class(args.driver)  # a name that is no driver is not recorded
            record_launch(args.session, Launch(args.driver, _read_config(args.config)))
        launch = recorded_launch(args.session)
        if launch is None:
            raise RobotError(f"no simulation is recorded for {args.session}; give --driver (and --config)")
        driver_class = load_driver_class(launch.driver)
        # The environment's own config.json, unless --robot-config names another; its "driver" part gives the
        # constructor defaults, and what the conversation's launch.json says takes their place.
        config = Config.read(args.robot_config or driver_class.config_path())
        _log_to_stderr(config.log_level)
        arguments = {**config.driver, **launch.config}
        try:
            driver = driver_class(**arguments)
        except TypeError as e:
            raise RobotError(f"cannot construct the {launch.driver} driver with {arguments}: {e}") from None
        run_simulation(driver, args.session, config=config)
    except KeyboardInterrupt:
        return 130
    except RobotError as e:
        print(f"robot: {e}", file=sys.stderr)
        return 1
    return 0


def _log_to_stderr(level: str = "INFO") -> None:
    """The robot layer's own log lines, on stderr. On the "robot" logger rather than the root one, which a
    simulator may take over when it starts (Isaac Sim does, and drops INFO lines)."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logger = logging.getLogger("robot")
    logger.addHandler(handler)
    logger.setLevel(level)
    logger.propagate = False


def _read_config(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {}
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise RobotError(f"no config file {path}") from None
    except json.JSONDecodeError as e:
        raise RobotError(f"invalid JSON in {path}: line {e.lineno} column {e.colno}: {e.msg}") from None
    if not isinstance(config, dict):
        raise RobotError(f"{path} must hold one JSON object")
    return config


if __name__ == "__main__":
    sys.exit(main())
