"""The front end's side of the robot: what a TUI (or a script) uses to set up and run a simulation.

    registry   environments by name, and their driver classes
    launch     how a conversation's simulation is started, and running it as a process of its own;
               resetting it is starting it over: stop it, record its launch again, start it
"""

from robot.base.frontend.launch import (
    Launch,
    SimulationPhase,
    SimulationProcess,
    SimulationStatus,
    read_launch,
    record_launch,
)
from robot.base.frontend.registry import environment_names, load_driver_class

__all__ = [
    "Launch",
    "SimulationPhase",
    "SimulationProcess",
    "SimulationStatus",
    "environment_names",
    "load_driver_class",
    "read_launch",
    "record_launch",
]
