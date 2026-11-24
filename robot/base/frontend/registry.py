"""Environments by name: each one's `RobotDriver`.

Each environment lives in its own folder next to base/ (e.g. robot/robodojo/) and registers its driver here. A
driver that is not registered can still be named as "module:Class" on the command line. Drivers are imported only
when loaded, so listing the environments starts no simulator. Only drivers are looked up by name, because a
simulation is started from the name its launch records; an environment's client is imported by the code that uses it.
"""

from __future__ import annotations

import importlib

from robot.base.errors import RobotError
from robot.base.simulation.driver import RobotDriver

# Environment name -> its driver, as "module:Class".
_DRIVERS: dict[str, str] = {
    "robodojo": "robot.robodojo.driver:RoboDojoDriver",
}


def environment_names() -> list[str]:
    """The registered environments, by name."""
    return sorted(_DRIVERS)


def load_driver_class(name: str) -> type[RobotDriver]:
    """The driver of environment `name`, or the class `name` points at as "module:Class".

    Raises RobotError for a name that is neither, a module that cannot be imported, or a class that is not a
    `RobotDriver` subclass.
    """
    target = _DRIVERS.get(name, name)
    module_name, _, class_name = target.partition(":")
    if not module_name or not class_name:
        registered = ", ".join(environment_names())
        raise RobotError(f"unknown environment {name!r}; registered: {registered}; or give a driver as module:Class")
    try:
        module = importlib.import_module(module_name)
    except ImportError as e:
        raise RobotError(f"cannot import driver module {module_name!r}: {e}") from None
    cls = getattr(module, class_name, None)
    if not (isinstance(cls, type) and issubclass(cls, RobotDriver)):
        raise RobotError(f"{target!r} is not a RobotDriver subclass")
    return cls
