"""Where each file of a conversation's robot folder lives.

Each conversation has its own robot folder, `sessions/<session>/robot/`, next to its runs and memory; one
simulation serves one conversation. The simulation's own files are at the top. Each body has a folder of its
own, and a node of a body reads and writes only there:

    tick.json                       the tick of the latest snapshot, of every body   simulation
    scene                           the whole scene, saved over after every tick     simulation
    launch.json                     which driver serves this conversation, and its   front end
                                    config: the scene the world starts as included
    simulation.log                  the simulation's output, as a process of its own front end
    recorder/                       the driver's videos, when it records             driver

    <body>/                         one body's folder (`body_dir`): all a node of that body sees
        body.json                   what the body is: its arms, cameras, actions     simulation, at start
        action.json                 per arm: who holds it, its current action        its node and simulation
        history.jsonl               every action that ended, one per line; debugging simulation
        state.json                  the latest state of its arms                     simulation
        observation.json            the latest observation of its cameras            simulation
        obs/<tick>/state.json       the state of that tick, kept                     simulation
        obs/<tick>/observation.json the observation of that tick, kept               simulation
        obs/<tick>/<camera>.jpg     that tick's images                               simulation

A function below that takes a `folder` for one of those per-body files takes the body's folder, not the
robot folder. Only this module decides where a file lives; everything else asks for it here.
"""

from __future__ import annotations

from pathlib import Path


def robot_dir(session_dir: Path | str) -> Path:
    """The robot folder of the conversation in `session_dir`."""
    return Path(session_dir) / "robot"


def body_dir(folder: Path, body: str) -> Path:
    """The folder of `body` in the robot folder `folder`."""
    return folder / body


# -- written once, at start ---------------------------------------------------------


def body_path(folder: Path) -> Path:
    """body.json of a body's folder: what that body is, and nothing of the others.

        {"base_pose": [x, y, z, qw, qx, qy, qz] or null,
         "arms": {arm: what it is}, "cameras": {camera: where it is}, "actions": {action type: how to send it}}

    The simulation writes it at start: the arms, cameras and action types the manifest gives the body, each with
    the driver's words for it. It is the one place a body is described; whoever reads what a body is reads this.
    """
    return folder / "body.json"


# -- changed by both sides ----------------------------------------------------------


def action_path(folder: Path) -> Path:
    return folder / "action.json"


def history_path(folder: Path) -> Path:
    """history.jsonl of a body's folder: every action of the body that ended, for whoever debugs; nodes do not read it."""
    return folder / "history.jsonl"


# -- snapshots ------------------------------------------------------------------------


def state_path(folder: Path, tick: int | None = None) -> Path:
    """state.json, the latest state; or, given `tick`, the state kept for it."""
    return folder / "state.json" if tick is None else tick_dir(folder, tick) / "state.json"


def observation_path(folder: Path, tick: int | None = None) -> Path:
    """observation.json, the latest observation; or, given `tick`, the observation kept for it."""
    return folder / "observation.json" if tick is None else tick_dir(folder, tick) / "observation.json"


def image_path(folder: Path, tick: int, camera: str) -> Path:
    return tick_dir(folder, tick) / f"{camera}.jpg"


def history_dir(folder: Path) -> Path:
    """`obs/`: one folder per tick that was published."""
    return folder / "obs"


def tick_dir(folder: Path, tick: int) -> Path:
    return history_dir(folder) / str(tick)


def tick_path(folder: Path) -> Path:
    """tick.json of the robot folder: written after every body has its snapshot of that tick."""
    return folder / "tick.json"


# -- the simulation's own -------------------------------------------------------------


def scene_path(folder: Path) -> Path:
    """The whole scene, in the driver's own format: a simulation started again carries on from it. Without
    it, a simulation starts from the scene its launch names; recording a launch drops it."""
    return folder / "scene"


# -- the front end's -------------------------------------------------------------------


def launch_path(folder: Path) -> Path:
    return folder / "launch.json"


def log_path(folder: Path) -> Path:
    return folder / "simulation.log"


def recorder_dir(folder: Path) -> Path:
    """Where a driver keeps its videos (`RobotDriver.folder` is the robot folder); nodes do not read them."""
    return folder / "recorder"
