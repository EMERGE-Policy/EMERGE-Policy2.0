"""Where each file of a conversation's robot folder lives.

Each conversation has its own robot folder, `sessions/<session>/robot/`, next to its runs and memory; one
simulation serves one conversation. The simulation's own files are at the top. Each body has a folder of its
own, and a node of a body reads and writes only there:

    status.json                     the tick of the latest snapshot, of every body,  simulation
                                    and how the task's episode stands at it
    scene                           the whole scene, saved over after every tick     simulation
    recorder/<start>_<camera>.mp4   each camera's video, a frame every tick, when    simulation
                                    the config records
    recorder/<camera>_latest.jpg    each camera's latest image, written over a few   simulation
                                    times a second while it records, to watch live
    launch.json                     which driver serves this conversation, and its   front end
                                    config: the scene the world starts as included
    simulation.log                  the simulation's output, as a process of its own front end

    <body>/                         one body's folder (`body_dir`): all a node of that body sees
        body.json                   what the body is: its arms, cameras, actions,    simulation, at start
                                    the shape of each arm's gripper
        gripper/<arm>/<mesh>        the meshes of the arm's gripper, as body.json    simulation, at start
                                    places them
        action.json                 per arm: who holds it, its current action        its node and simulation
        history.jsonl               every action that ended, one per line; debugging simulation
        state.json                  the latest state of its arms                     simulation
        observation.json            the latest observation of its cameras            simulation
        obs/<tick>/state.json       the state of that tick, kept                     simulation
        obs/<tick>/observation.json the observation of that tick, kept               simulation
        obs/<tick>/execution.json   preceding tick and actions ending here           simulation
        obs/<tick>/<camera>.jpg     that tick's images                               simulation
        obs/<tick>/<camera>_depth.npz
                                    that tick's depth images, of cameras with depth  simulation

A function below that takes a `folder` for one of those per-body files takes the body's folder, not the
robot folder. Only this module decides where a file lives; everything else asks for it here.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import datetime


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
         "arms": {arm: what it is}, "cameras": {camera: where it is}, "actions": {action type: how to send it},
         "grippers": {arm: [{"mesh", "pose", "opening"}, ...]}}

    The simulation writes it at start: the arms, cameras and action types the manifest gives the body, each with
    the driver's words for it, and each arm's gripper part by part (`GripperPart`), its mesh copied into the
    body's folder (`gripper_dir`) and named by its path relative to the conversation's folder; an arm the driver
    does not describe a gripper of has none. It is the one place a body is described; whoever reads what a body is
    reads this.
    """
    return folder / "body.json"


def gripper_dir(folder: Path, arm: str) -> Path:
    """The folder of a body's folder that holds the meshes of `arm`'s gripper."""
    return folder / "gripper" / arm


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


def execution_path(folder: Path, tick: int) -> Path:
    """Actions of this body that produced this snapshot. Absent at the start of a simulation."""
    return tick_dir(folder, tick) / "execution.json"


def image_path(folder: Path, tick: int, camera: str) -> Path:
    return tick_dir(folder, tick) / f"{camera}.jpg"


def depth_path(folder: Path, tick: int, camera: str) -> Path:
    """The camera's depth image of `tick`: NumPy's .npz, its H×W float32 array under "depth", metres."""
    return tick_dir(folder, tick) / f"{camera}_depth.npz"


def history_dir(folder: Path) -> Path:
    """`obs/`: one folder per tick that was published."""
    return folder / "obs"


def tick_dir(folder: Path, tick: int) -> Path:
    return history_dir(folder) / str(tick)


def snapshot_tick(folder: Path, path: Path) -> int | None:
    """The tick of the snapshot that `path` is a file of, in the body's folder `folder`; None for any other path."""
    tick = path.parent.name
    return int(tick) if path.parent.parent == history_dir(folder) and tick.isdigit() else None


def status_path(folder: Path) -> Path:
    """status.json of the robot folder: the tick every body has its snapshot of, and the task's episode at that
    tick (`snapshots.Episode`). Written after the snapshots, for whoever watches; nothing is decided on it."""
    return folder / "status.json"


# -- the simulation's own -------------------------------------------------------------


def scene_path(folder: Path) -> Path:
    """The whole scene, in the driver's own format: a simulation started again carries on from it. Without
    it, a simulation starts from the scene its launch names; recording a launch drops it."""
    return folder / "scene"


def recorder_dir(folder: Path) -> Path:
    """Where the simulation keeps its videos, when its config records; for people watching, nodes do not read them."""
    return folder / "recorder"


def video_path(folder: Path, started: datetime, camera: str) -> Path:
    """The video of `camera` kept by the simulation that started recording at `started`: one per simulation, so a
    simulation started again does not write over the earlier ones."""
    return recorder_dir(folder) / f"{started:%Y-%m-%d_%H-%M-%S}_{camera}.mp4"


def latest_image_path(folder: Path, camera: str) -> Path:
    """`camera`'s latest image while the simulation records: written over a few times a second, to watch the robot
    live; a video is whole only once its simulation closes it."""
    return recorder_dir(folder) / f"{camera}_latest.jpg"


# -- the front end's -------------------------------------------------------------------


def launch_path(folder: Path) -> Path:
    return folder / "launch.json"


def log_path(folder: Path) -> Path:
    return folder / "simulation.log"
