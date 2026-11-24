"""Run the simulation of one conversation.

    python -m robot --session <folder>
        start the simulation recorded for the conversation, carrying on from its saved scene
    python -m robot --session <folder> --driver <name or module:Class> [--config driver.json]
        record a new simulation for it first, starting over from the scene its config names

--session is the conversation folder, sessions/<session>/ in the workspace; the robot files go in its
robot/ folder, the record in robot/launch.json. The config file holds one JSON object, the driver's
constructor arguments, the scene to start from included (RoboDojo: {"task": "stack_bowls", "layout_id": 0}).
The launch is recorded only after the driver is constructed successfully. Recording the same simulation again
is how a conversation is reset by hand. Ctrl+C stops the simulation; unfinished actions are failed and the
simulator is closed.

The environment's config.json (`RobotDriver.config_path`, robot/robodojo/config.json; --robot-config names another)
holds the knobs, for tuning and debugging. Every key may be left out; a key it does not know, or a value of the
wrong kind, is refused before anything is recorded, so a typo is never taken for the default:

    {"poll_interval": 0.01, "jpeg_quality": 95, "log_level": "INFO", "save_scene": true, "record": false,
     "driver": {"device_id": 0}}

    log_level   how much the robot layer logs: DEBUG, INFO (when left out), WARNING or ERROR
    driver      defaults for the driver's constructor arguments; the launch's config (the task, say) takes the place
                of the same key here. A key that is null, here or there, is as if left out: the one below it holds,
                the driver's own default last
    the rest    `run_simulation`'s keyword arguments of the same names, which say what each one does

Who owns which arm is not here: that is the manifest.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from robot.base.errors import RobotError
from robot.base.frontend.launch import Launch, read_launch, record_launch
from robot.base.frontend.registry import load_driver_class
from robot.base.simulation.loop import run_simulation

# config.json's keys, each with what its value must be, as JSON gives it.
_CONFIG_KEYS: dict[str, tuple[str, Callable[[Any], bool]]] = {
    "poll_interval": ("a number above 0", lambda value: type(value) in (int, float) and 0 < value < math.inf),
    "jpeg_quality": ("a whole number from 1 to 100", lambda value: type(value) is int and 1 <= value <= 100),
    "save_scene": ("true or false", lambda value: type(value) is bool),
    "record": ("true or false", lambda value: type(value) is bool),
    "log_level": ("DEBUG, INFO, WARNING or ERROR", lambda value: value in ("DEBUG", "INFO", "WARNING", "ERROR")),
    "driver": ("a JSON object", lambda value: type(value) is dict),
}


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
            launch = Launch(args.driver, json.loads(args.config.read_text(encoding="utf-8")) if args.config else {})
        else:
            launch = read_launch(args.session)
            if launch is None:
                raise RobotError(f"no simulation is recorded for {args.session}; give --driver (and --config)")

        driver_class = load_driver_class(launch.driver)
        config_file = args.robot_config or driver_class.config_path()
        config = json.loads(config_file.read_text(encoding="utf-8")) if config_file else {}
        for key, value in config.items():
            if key not in _CONFIG_KEYS:
                raise RobotError(f"unknown key {key!r} in {config_file}; the keys are {list(_CONFIG_KEYS)}")
            expected, valid = _CONFIG_KEYS[key]
            if not valid(value):
                raise RobotError(f"{key!r} in {config_file} must be {expected}, got {value!r}")
        # `log_level` and `driver` are for starting; what is left of config.json are the simulation's knobs.
        log_level, driver_defaults = config.pop("log_level", "INFO"), config.pop("driver", {})

        # Isaac Sim takes over the root logger and drops INFO lines, so robot uses its own handler.
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        logger = logging.getLogger("robot")
        logger.addHandler(handler)
        logger.setLevel(log_level)
        logger.propagate = False

        # Launch arguments override the environment's defaults; null leaves the next source's value in place.
        arguments = {key: value for given in (driver_defaults, launch.config) for key, value in given.items()
                     if value is not None}
        driver = driver_class(**arguments)
        if args.driver is not None:
            record_launch(args.session, launch)
        run_simulation(driver, args.session, **config)
    except KeyboardInterrupt:
        return 130
    except RobotError as e:
        print(f"robot: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
