"""`RobotDriver`: what a simulator implements to run behind the robot folder.

`run_simulation` owns the beat: when a tick happens, when a snapshot is taken, and what the files say.
A driver only knows its simulator: what its arms, cameras and action types are and how long a tick lasts,
how to start it in the scene its config names and stop it, how to read the arms and cameras, how far the task's
episode has got, how to advance one tick with every arm's current action, and how to save the whole scene to a
file and bring it back exactly. Saved scenes are the simulation's own business: it saves one after every tick
and brings it back when started again, so a simulation killed and started again carries on where it was; nodes
never see them. Resetting needs nothing more: a reset is the simulation closed and started again without its
saved scene.

A driver does not share its parts out among bodies. It says what each part is (`arms()`, `cameras()`,
`actions()`, and the shape of each arm's gripper, `gripper()`) and hands over its hand-written manifest, which
does the sharing; the simulation writes each body's share, in the driver's words, into that body's body.json, the
one place anyone reads what a body is.

Arms are exposed to nodes one by one. Combining them into one simulator step, for a simulator that
steps all arms at once, is the driver's job in `execute_action`.

What a driver can start from is listed by `scenes()`, without starting anything, so a front end (the TUI)
can offer the choice before a simulation runs.

How far the episode has got (`get_score`, `is_success`, `get_steps`, `get_step_limit`, `get_end_reason`) is read
with every snapshot and goes to status.json only, for whoever watches. The simulation decides nothing on it: when
it ends is `is_finished()` alone.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from robot.base.protocol.manifest import Manifest
from robot.base.protocol.snapshots import EndReason


@dataclass(frozen=True)
class SceneChoice:
    """One scene a simulation can start from.

    `group` and `name` are what a person picks from, e.g. a task and one of its layouts. `config` is what the
    driver is constructed with to start there (JSON-ready): a config names its scene.
    """

    group: str
    name: str
    config: dict[str, Any]


@dataclass(frozen=True)
class ActionSpec:
    """One action type a driver carries out.

    `text` is all anyone reads of it, as it is, in body.json: its parameters with their defaults, and what it
    does; poses in it are in the body's frame. `poses` names the parameters that are poses ([x, y, z, qw, qx,
    qy, qz]): a node gives them in its body's frame, and the simulation turns them into the world frame before
    `execute_action` gets them, so a driver always works in the world frame.
    """

    text: str
    poses: tuple[str, ...] = ()


@dataclass(frozen=True)
class GripperPart:
    """One rigid part of an arm's gripper, as a mesh: for whoever draws the gripper where it is not, or checks what
    it would run into there.

    `mesh` is the part's mesh file, in a format trimesh reads (STL, OBJ, ...), in metres. `pose` [x, y, z, qw, qx,
    qy, qz] places the mesh's frame in the end effector's frame (that of `get_ee_pose`) with the gripper's opening
    at 0 (`get_gripper`). `opening` is how far the part moves in the end effector's frame, in metres, as the
    opening goes from 0 to 1, in proportion: zero for a part that does not move, such as the palm.
    """

    mesh: Path
    pose: tuple[float, ...]
    opening: tuple[float, float, float] = (0.0, 0.0, 0.0)


class RobotDriver(ABC):
    """One simulator. The constructor takes the configuration only, the scene to start in included; `start()`
    does the heavy work."""

    @classmethod
    def scenes(cls) -> list[SceneChoice]:
        """What this simulator can start from; cheap, nothing is started. Empty when it cannot say."""
        return []

    @classmethod
    def config_path(cls) -> Path | None:
        """This environment's config.json, which `python -m robot` reads (robot/__main__.py); None when it has none."""
        return None

    # -- the robot (asked once, after start) ---------------------------------

    @abstractmethod
    def arms(self) -> dict[str, str]:
        """Every arm, with what it is: {"left_arm": "ARX X5 arm: 6 joints, parallel gripper; ...", ...}."""

    @abstractmethod
    def cameras(self) -> dict[str, str]:
        """Every camera, with where it is: {"cam_head": "fixed, above and behind the table", ...}."""

    @abstractmethod
    def actions(self) -> dict[str, ActionSpec]:
        """Every action type `execute_action` carries out."""

    def gripper(self, arm: str) -> list[GripperPart]:
        """The arm's gripper, part by part, as the end effector carries it; empty when the driver does not say."""
        return []

    @abstractmethod
    def manifest(self) -> Manifest:
        """Who owns which arm and camera, and may send which action types: the bodies, written down by hand
        (see `protocol.manifest`).

        It must own exactly `arms()` and `cameras()`, and allow no action type `actions()` lacks; the simulation
        refuses to run otherwise.
        """

    @abstractmethod
    def tick_seconds(self) -> float:
        """How long one tick (one `execute_action`) lasts in the simulated world, in seconds: the videos, a frame a
        tick, play in real time at one over it frames a second."""

    # -- one snapshot (all called within one tick, while the world stands still) -----

    @abstractmethod
    def get_joint_positions(self, arm: str) -> list[float]:
        """The arm's measured joint angles, in radians."""

    @abstractmethod
    def get_ee_pose(self, arm: str) -> list[float]:
        """The arm's measured end-effector pose [x, y, z, qw, qx, qy, qz], world frame, metres.

        The end effector is the gripper's grasp point: what is held between the fingers is held there. A pose
        an action takes for the end effector (`ActionSpec.poses`) is the same point, so a point seen on an
        object is where to send the end effector to grasp it. How its axes lie on the gripper is the driver's
        to say, in the arm's words of `arms()`.
        """

    @abstractmethod
    def get_gripper(self, arm: str) -> float:
        """The measured gripper opening, from 0 (closed) to 1 (fully open)."""

    @abstractmethod
    def get_images(self) -> dict[str, np.ndarray]:
        """Every camera's current image: {camera: H×W×3 uint8 RGB array}, all taken at this moment.

        Current means rendered for the world as it is now: a simulator that does not render while it steps renders
        here. While the config records, the simulation asks for them after every tick too, for its videos.
        """

    def get_depths(self) -> dict[str, np.ndarray]:
        """The depth images of the cameras that measure depth, taken with `get_images`: {camera: H×W float32
        array}, metres, NaN where nothing was measured. Pixel for pixel the camera's image of `get_images`.

        A value is the distance to the image plane, the point's z in the camera's frame (see `get_extrinsics`),
        not its distance from the camera. A camera without depth is left out: none, unless a driver says so.
        """
        return {}

    @abstractmethod
    def get_intrinsics(self, camera: str) -> np.ndarray:
        """The camera's 3×3 intrinsic matrix [[fx, 0, cx], [0, fy, cy], [0, 0, 1]], pixels: pixel (u, v) is
        column u from the left and row v from the top."""

    @abstractmethod
    def get_extrinsics(self, camera: str) -> np.ndarray:
        """The camera's 4×4 camera-to-world matrix, in the world frame of the end-effector poses.

        The camera's frame is the optical one of OpenCV and ROS: x to the right of the image, y down it, z
        along the line of sight, so a point [x, y, z] in it lies at pixel (fx·x/z + cx, fy·y/z + cy).
        """

    def get_extra(self) -> dict[str, Any]:
        """Optional fields for the observation's `extra`, e.g. the task instruction. JSON-ready."""
        return {}

    # -- the task's episode (read with every snapshot, for status.json) -------------
    #
    # Readings of what the environment has already settled, taken with the snapshot: none advances the world,
    # carries out an action, registers the task's checks again or settles the episode.

    @abstractmethod
    def get_score(self) -> float:
        """The task's current score, on the environment's own scale (the driver's documentation says which)."""

    @abstractmethod
    def is_success(self) -> bool:
        """Whether the episode has achieved the task."""

    @abstractmethod
    def get_steps(self) -> int:
        """The environment steps the current episode has used: counted again from 0 in a new episode, carried on
        in one brought back by `load_scene`."""

    @abstractmethod
    def get_step_limit(self) -> int | None:
        """The episode's step limit in force: the one configured, else the task's own; None when it has none."""

    @abstractmethod
    def get_end_reason(self) -> EndReason | None:
        """Why the episode ended: "success", "step_limit" (out of steps without succeeding) or "failure" (the
        environment judged it failed); None while it goes on. A failed action alone does not end it."""

    # -- execution -------------------------------------------------------------

    @abstractmethod
    def execute_action(self, actions: dict[str, dict[str, Any]]) -> dict[str, str]:
        """Advance the simulation by one tick, each arm doing its current action.

        `actions` maps every arm that has an action to {"id", "action_type", "parameters"}; an arm not in
        it holds still. An id seen for the first time is an action that starts with this tick, and an id
        no longer passed is one the driver can forget. How the arms combine into one simulator step is
        decided here.

        Returns {arm: result} for the actions that ended with this tick. A result is one readable
        sentence, as in 1.0: one starting with "Error:" or "Failed:" fails the action, any other
        completes it. Only action types of `actions()` are passed, and only to arms whose body may send
        them; parameters the driver cannot carry out should end the action at once with a "Failed: ..."
        result. An exception fails every action passed in.
        """

    # -- scenes (used by the simulation only) ------------------------------------

    @abstractmethod
    def save_scene(self, path: Path) -> None:
        """Write the whole scene of this moment to the file `path`, so that `load_scene` can bring it back exactly.

        Everything that makes the world what it is: every object's pose and velocity, joints, deformables
        and fluids, the last command each arm was given, how far the task has gone. The format is the
        driver's own. It is called after every tick, so it should be quick; a slow one can copy the state
        in memory and write it on a thread of its own, as long as the file is complete when it returns.
        """

    @abstractmethod
    def load_scene(self, path: Path) -> None:
        """Bring back the scene `save_scene` wrote to `path`, over the one `start()` began in.

        Called once, right after `start()`, when the conversation has a saved scene. Return once the world
        is exactly as stored and a snapshot can be taken. When the file is missing or unreadable, or is not
        a scene of this config, raise.
        """

    # -- lifecycle -----------------------------------------------------------------

    @abstractmethod
    def start(self) -> None:
        """Start the simulator in the scene the config names, ready for a snapshot.

        When the conversation has a saved scene, the simulation brings it back right after, with `load_scene`.
        """

    @abstractmethod
    def close(self) -> None:
        """Stop the simulator and release what it holds. Must be safe after a failed start, and twice."""

    def is_finished(self) -> bool:
        """Whether the simulation should end now, e.g. its episode is over. Asked every round."""
        return False
