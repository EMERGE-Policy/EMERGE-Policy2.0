"""What every environment builds on: the robot layer, minus any one simulator.

Three sides that never call each other, and the files they share:

    protocol/     the robot folder: where each file is, what it holds, how it is written
    client/       the users' side: read a body, hold its arms, send it actions
    simulation/   the simulator's side: a driver, run on one clock behind the robot folder
    frontend/     the front end's side: start a simulation, stop it, start it over
    errors        the errors all sides raise

An environment (e.g. robot/robodojo/) subclasses `RobotDriver` to run its simulator, registered by name in
`frontend/registry`, and may subclass `RobotClient` to give its nodes helpers for its own actions.
"""

from robot.base.client import RobotClient, body_names
from robot.base.errors import ArmBusy, ArmHeld, BodyViolation, ManifestError, RobotError
from robot.base.frontend import (
    Launch,
    SimulationPhase,
    SimulationProcess,
    SimulationStatus,
    environment_names,
    load_driver_class,
    read_launch,
    record_launch,
)
from robot.base.simulation import ActionSpec, RobotDriver, SceneChoice, run_simulation

__all__ = [
    "ActionSpec",
    "ArmBusy",
    "ArmHeld",
    "BodyViolation",
    "ManifestError",
    "Launch",
    "RobotClient",
    "RobotDriver",
    "RobotError",
    "SceneChoice",
    "SimulationPhase",
    "SimulationProcess",
    "SimulationStatus",
    "body_names",
    "environment_names",
    "load_driver_class",
    "read_launch",
    "record_launch",
    "run_simulation",
]
