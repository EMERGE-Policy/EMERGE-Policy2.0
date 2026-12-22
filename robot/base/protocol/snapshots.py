"""state.json and observation.json: what one tick shows the nodes of one body. status.json: the tick, and the episode.

A **snapshot** is everything a node can see of the world at one tick, taken in one go while it stands
still. It has two halves, kept in two files of the body's folder:

    state        the joints, end-effector pose and gripper of the body's arms     state.json
    observation  the images and matrices of the cameras it sees, and `extra`      observation.json

Every body has a snapshot of its own for each tick, cut from the same moment of the world: only its own arms,
its own cameras and the shared ones, poses in its own frame. (The **scene** is something else: what the
simulation needs to bring the world back. Nodes never see it.)

A snapshot is published once and never changed, so nothing here takes a lock. Its files are written in an
order readers can rely on:

    1. obs/<tick>/actions.json        for an execution, its previous tick and this body's commands with senders
       obs/<tick>/<camera>.jpg        the images and depth images, written while the snapshot is taken
       obs/<tick>/<camera>_depth.npz
    2. obs/<tick>/state.json          the two halves, kept under the tick
       obs/<tick>/observation.json
    3. observation.json               the latest observation
    4. state.json                     the latest state, last of all

so once state.json shows a tick, every file of that tick is in place. All bodies are published before
status.json, in the robot folder, shows the tick: it says every body has its snapshot. It shows the task's
episode at that same tick too (`Episode`: score, success, whether and why it ended, steps), read from the
driver with the snapshot. That part is for whoever watches (a person, a front end): the simulation decides
nothing on it, and nodes are not shown it.

    {"tick": 728, "score": 15.0, "success": false, "ended": false, "end_reason": null,
     "steps": 320, "step_limit": 800}

Image and depth paths are relative to the conversation folder, as every path handed out in a conversation is.

A camera's matrices place its pixels in the body's frame. Its frame is OpenCV's (x right, y down, z along the
line of sight), and a depth value d is the distance to the image plane, the point's z in that frame, not its
distance from the camera. So the pixel at column u and row v lies at

    [(u - cx) d / fx, (v - cy) d / fy, d]     in the camera's frame, with fx, fy, cx, cy from `intrinsics`
    extrinsics @ [that, 1]                    in the body's frame
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from robot.base.protocol.fileio import read_json, write_json
from robot.base.protocol.paths import body_dir, history_dir, observation_path, state_path, status_path

# Why an episode ended: its task succeeded; it ran out of steps without succeeding; its environment judged it failed.
EndReason = Literal["success", "step_limit", "failure"]


@dataclass(frozen=True)
class ArmState:
    """One arm, as measured."""

    joint_positions: list[float]  # radians
    ee_pose: list[float]  # [x, y, z, qw, qx, qy, qz], in the body's frame, metres
    gripper: float  # 0 closed .. 1 fully open


@dataclass(frozen=True)
class State:
    """state.json: the arms of one body at `tick`."""

    tick: int
    arms: dict[str, ArmState]


@dataclass(frozen=True)
class Camera:
    """One camera: its image, its depth image if it measures depth, and the matrices that place them."""

    image: str  # the JPEG, relative to the conversation folder
    depth: str | None  # the .npz of its depth image, relative to the conversation folder; None without depth
    intrinsics: list[list[float]]  # 3×3, pixels
    extrinsics: list[list[float]]  # 4×4, camera (OpenCV's frame) to the body's frame


@dataclass(frozen=True)
class Observation:
    """observation.json: the cameras one body sees at `tick`, and the `extra` fields it may see."""

    tick: int
    cameras: dict[str, Camera]
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Snapshot:
    """The state and the observation of one body at one tick."""

    state: State
    observation: Observation

    def __post_init__(self) -> None:
        if self.state.tick != self.observation.tick:
            raise ValueError(f"a snapshot is of one tick: state {self.state.tick}, observation {self.observation.tick}")

    @property
    def tick(self) -> int:
        return self.state.tick


@dataclass(frozen=True)
class Episode:
    """How the task's episode stands at one tick: status.json, besides the tick. Only shown, never acted on."""

    score: float  # the task's own score, on its environment's own scale
    success: bool  # whether the episode has achieved the task
    ended: bool  # whether the episode is over (not whether the simulation is): it is once it has an end reason
    end_reason: EndReason | None  # None while it goes on
    steps: int  # the environment steps the episode has used: not the tick, which goes on across episodes
    step_limit: int | None  # the episode's step limit in force; None when it has none


def publish(folder: Path, snapshot: Snapshot) -> None:
    """Write one body's snapshot, in `folder`, the body's folder, in the order above. Its images and depth images
    must already be written."""
    tick = snapshot.tick
    state, observation = asdict(snapshot.state), asdict(snapshot.observation)
    write_json(state_path(folder, tick), state)
    write_json(observation_path(folder, tick), observation)
    write_json(observation_path(folder), observation)
    write_json(state_path(folder), state)


def publish_all(folder: Path, snapshots: Mapping[str, Snapshot], episode: Episode) -> None:
    """Write every body's snapshot, in `folder`, the robot folder, then status.json, with `episode`. All are of one
    tick."""
    ticks = {snapshot.tick for snapshot in snapshots.values()}
    if len(ticks) != 1:
        raise ValueError(f"the snapshots of one moment are of one tick, got {sorted(ticks)}")
    for body, snapshot in snapshots.items():
        publish(body_dir(folder, body), snapshot)
    write_json(status_path(folder), {"tick": ticks.pop(), **asdict(episode)})


def next_tick(folder: Path) -> int:
    """Where the ticks go on from: one past the last snapshot kept, or 0 for the first."""
    last = latest_tick(folder)
    return 0 if last is None else last + 1


def latest_tick(folder: Path) -> int | None:
    """The last tick this robot folder kept a snapshot of, in any body; None before the first."""
    ticks: list[int] = []
    status = read_json(status_path(folder))
    if isinstance(status, dict) and isinstance(status.get("tick"), int):
        ticks.append(status["tick"])
    for body in folder.iterdir() if folder.is_dir() else ():
        history = history_dir(body)
        if history.is_dir():
            ticks.extend(int(path.name) for path in history.iterdir() if path.name.isdigit())
    return max(ticks, default=None)
