"""The robot layer: simulators served to EMERGE nodes through the files in `sessions/<session>/robot/`.

    base/        what every environment builds on: the robot folder (protocol/), the nodes' side
                 (client/), the simulator's side (simulation/) and the front end's (frontend/)
    <env>/       one folder per environment (e.g. robodojo/): its driver, built on base

The beat, the file formats and the driver contract are described in docs/robot-interface.md.
"""

from robot.base import (
    ActionSpec,
    ArmBusy,
    ArmHeld,
    BodyViolation,
    GripperPart,
    ManifestError,
    Launch,
    RobotClient,
    RobotDriver,
    RobotError,
    SceneChoice,
    SimulationPhase,
    SimulationProcess,
    SimulationStatus,
    body_names,
    environment_names,
    load_driver_class,
    read_launch,
    record_launch,
    run_simulation,
)

__all__ = [
    "ActionSpec",
    "ArmBusy",
    "ArmHeld",
    "BodyViolation",
    "GripperPart",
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
