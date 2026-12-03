"""`RobotClient`: one body of the robot, as whoever uses it sees it, through the conversation's robot folder.

A client is made for one body and reads and writes that body's folder only: what the body is, its state and
observations (poses in its own frame), and its arms' actions. What it hands back is what was asked for, never
where it lies: an observation's images and depth images come as absolute paths of files, which are never
rewritten. `locate_pixels` and `grasp_preview` use the depth and camera matrices taken with the image.
`body_names` says which bodies there are.

An action says what an arm is to do, not for how long: the driver works out how many ticks it takes.

Reading needs nothing but the conversation and the body. Holding, releasing and sending act on the robot, so
they need to know who acts: `run` and `node`, written into the body's action.json as the holder of an arm and
the sender of an action. Every method is one read of the body's folder, or one change to its action.json under
its lock, and returns at once: nothing here waits for the simulation.

    robot = RobotClient(session_dir, "left")                                  # to read
    robot = RobotClient(ctx.session_dir, "left", run=ctx.run_id, node=ctx.node_id)     # to act as well

An environment's client subclasses it and adds helpers for its own actions (`RoboDojoClient.move_joints`).

The rules it keeps whenever it changes action.json:

    who     holding, releasing and sending need a run and a node                 RobotError
    own     an arm or an action type that is not the body's is refused           BodyViolation
    held    an arm another node of this run holds is not this node's to use      ArmHeld
    busy    an arm with an unfinished action of this run takes no new one        ArmBusy
    whole   a send to several arms adds all of its actions or none: a refusal
            raises inside `ActionFile.edit`, which then writes nothing

Within a conversation one run uses the robot at a time. What a run that has ended left behind (its holders,
its unfinished actions) does not stand in the way of the next one.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from robot.base.client.grasp_preview import project_grasp
from robot.base.errors import ArmBusy, ArmHeld, BodyViolation, RobotError
from robot.base.protocol.actions import Action, ActionFile, Arm, Holder, new_id
from robot.base.protocol.fileio import read_json
from robot.base.protocol.frames import pose_matrix
from robot.base.protocol.paths import (
    body_dir, body_path, depth_path, observation_path, robot_dir, snapshot_tick, state_path,
)

# How far around a located pixel, in pixels, the nearest and farthest depth are looked for.
EDGE_RADIUS = 3
# Below this largest component, a quaternion carries no usable rotation.
_MIN_QUATERNION_COMPONENT = 1e-12


def body_names(session_dir: Path | str) -> list[str]:
    """The bodies of the conversation's robot, by name: those its simulation has described. Empty before it has."""
    folder = robot_dir(session_dir)
    if not folder.is_dir():
        return []
    return sorted(body.name for body in folder.iterdir() if body_path(body).is_file())


class RobotClient:
    """`body` of the robot of the conversation in `session_dir`, used by node `node` of run `run` when it acts."""

    def __init__(self, session_dir: Path | str, body: str, run: str | None = None, node: str | None = None) -> None:
        self.session_dir = Path(session_dir).resolve()
        self.body = body
        self.run = run
        self.node = node
        root = robot_dir(self.session_dir)
        self.folder = body_dir(root, body)
        record_path = body_path(self.folder)
        if self.folder.parent != root or self.folder.name != body or record_path.resolve() != record_path:
            raise RobotError(f"no body {body!r}; give a name as body_names gives it")
        record = read_json(record_path)
        if record is None:
            raise RobotError(f"no body {body!r}; the robot's bodies are {body_names(self.session_dir)}")
        # The arms and action types this client may use, as the simulation wrote them at start.
        self._arms: dict[str, str] = record["arms"]
        self._actions: dict[str, str] = record["actions"]

    # -- reading -----------------------------------------------------------------------

    def read_body(self) -> dict[str, Any]:
        """What the body is (body.json): {"base_pose", "arms", "cameras", "actions"}, every arm, camera and action
        type with the driver's words for it; nothing of the other bodies."""
        return read_json(body_path(self.folder))

    def read_state(self, tick: int | None = None) -> dict[str, Any] | None:
        """The latest state, or the one of `tick`: {"tick", "arms": {arm: {"joint_positions", "ee_pose",
        "gripper"}}}, poses in the body's frame. None when there is no such state.

        state.json is written last of its tick, so once it shows a tick, `read_observation(state["tick"])`
        is the observation taken with it.
        """
        return read_json(state_path(self.folder, tick))

    def read_observation(self, tick: int | None = None) -> dict[str, Any] | None:
        """The latest observation, or the one of `tick`: {"tick", "cameras": {camera: {"image", "depth",
        "intrinsics", "extrinsics"}}, "extra"}, every camera this body sees. None when there is no such observation.

        "image" is the absolute path of a JPEG file; "depth" that of the camera's depth image, an .npz file whose
        H×W float32 array "depth" is in metres, NaN where nothing was measured, or None for a camera without
        depth. The extrinsics take the camera's frame (OpenCV's) to the body's; how a pixel and its depth make a
        point is in `protocol.snapshots`, and `locate_pixels` does it.
        """
        observation = read_json(observation_path(self.folder, tick))
        if observation is not None:
            for camera in observation["cameras"].values():
                camera["image"] = str(self.session_dir / camera["image"])
                if camera["depth"] is not None:
                    camera["depth"] = str(self.session_dir / camera["depth"])
        return observation

    def locate_pixels(self, image: Path | str, pixels: Sequence[Sequence[float]]) -> dict[str, Any]:
        """Where pixels of a snapshot's camera image lie in the body's frame, by the depth taken with that image.

        `image` is the image's absolute path, as `read_observation` gives it: the depth, intrinsics and extrinsics
        are those of the same camera at the same snapshot, never a later one's. A pixel is [u, v]: column u from
        the left, row v from the top, fractions allowed. Returns {"camera", "points"}: for each pixel, in order,
        {"pixel", "point", "depth", "depth_around"}: the point [x, y, z] the depth shows there, metres in the
        body's frame (that of its end-effector poses), or None where nothing was measured; the depth itself; and
        the nearest and farthest depth within EDGE_RADIUS pixels, which differ by centimetres where the pixel
        lies on an edge.

        Raises RobotError when `image` is not a camera image of this body's snapshots, its camera measures no
        depth, or a pixel is outside it.
        """
        camera, entry, depth = self._read_depth_camera(image)
        inverse_intrinsics = np.linalg.inv(np.asarray(entry["intrinsics"], dtype=float))
        extrinsics = np.asarray(entry["extrinsics"])
        height, width = depth.shape
        points = []
        for u, v in pixels:
            if not (0 <= u <= width - 1 and 0 <= v <= height - 1):
                raise RobotError(f"pixel {[u, v]} is outside the {width}x{height} image of {camera!r}")
            column, row = round(u), round(v)
            d = float(depth[row, column])
            around = depth[max(row - EDGE_RADIUS, 0):row + EDGE_RADIUS + 1,
                           max(column - EDGE_RADIUS, 0):column + EDGE_RADIUS + 1]
            around = around[np.isfinite(around)]
            point = None
            if np.isfinite(d):
                camera_point = (inverse_intrinsics @ [u, v, 1.0]) * d
                point = (extrinsics @ [*camera_point, 1.0])[:3].tolist()
            points.append({
                "pixel": [u, v],
                "point": point,
                "depth": d if np.isfinite(d) else None,
                "depth_around": [float(around.min()), float(around.max())] if around.size else None,
            })
        return {"camera": camera, "points": points}

    def grasp_preview(
        self, image: Path | str, pose: Sequence[float], jaw_width: float, finger_length: float,
        tolerance: float = 0.01,
    ) -> dict[str, Any]:
        """Where a target gripper would appear in a camera image, with same-snapshot depth ordering.

        `pose` is [x, y, z, qw, qx, qy, qz] in the body's frame, at the grasp centre, metres. The width,
        finger length and depth tolerance are in metres. Returns the camera, projected segments and centre.
        Raises RobotError for invalid geometry, an invalid snapshot, or mismatched image and depth sizes.
        The schematic only describes depth ordering. No arm is held or moved.
        """
        values = np.asarray(pose, dtype=float)
        if values.shape != (7,) or not np.all(np.isfinite(values)):
            raise RobotError("pose must be seven finite values with a nonzero quaternion")
        scale = np.max(np.abs(values[3:]))
        if scale < _MIN_QUATERNION_COMPONENT:
            raise RobotError("pose quaternion must have a component of magnitude at least 1e-12")
        path = Path(image).resolve()
        camera, entry, depth = self._read_depth_camera(path)
        try:
            with Image.open(path) as source:
                size = (source.height, source.width)
        except OSError as e:
            raise RobotError(f"cannot read the RGB image of camera {camera!r}") from e
        if depth.shape != size:
            raise RobotError(f"the depth of camera {camera!r} does not match the RGB image size")
        # Scale the quaternion before pose_matrix normalizes it, so its norm cannot overflow.
        values = np.concatenate((values[:3], values[3:] / scale))
        try:
            preview = project_grasp(pose_matrix(values), entry["intrinsics"], entry["extrinsics"], depth,
                                    jaw_width, finger_length, tolerance)
        except ValueError as e:
            raise RobotError(str(e)) from e
        return {"camera": camera, **preview}

    def _read_depth_camera(self, image: Path | str) -> tuple[str, dict[str, Any], np.ndarray]:
        """The camera and its depth, taken with this image rather than at the latest tick."""
        path = Path(image).resolve()
        tick = snapshot_tick(self.folder, path)
        observation = None
        if tick is not None:
            record = observation_path(self.folder, tick)
            if record.resolve() == record:
                observation = self.read_observation(tick)
        cameras = observation["cameras"] if observation is not None and observation["tick"] == tick else {}
        camera = next((name for name, entry in cameras.items() if entry["image"] == str(path)), None)
        if camera is None or tick is None:
            raise RobotError(f"{image} is not a camera image of body {self.body!r}; give one as read_observation gives it")
        entry = cameras[camera]
        if entry["depth"] is None:
            raise RobotError(f"camera {camera!r} measures no depth")
        expected = depth_path(self.folder, tick, camera)
        if Path(entry["depth"]).resolve() != expected or expected.resolve() != expected:
            raise RobotError(f"depth of camera {camera!r} does not belong to this snapshot")
        with np.load(expected) as archive:
            depth = archive["depth"]
        return camera, entry, depth

    def read_action(self, arm: str) -> dict[str, Any] | None:
        """The arm's current action, or the last one it did, with its status and result; None when it has had none.

        Only the current one: the actions before it are in the body's history.jsonl, for debugging, not for nodes.
        """
        self._own_arm(arm)
        action = ActionFile.read(self.folder).arm(arm).action
        return action.to_json() if action is not None else None

    # -- acting -------------------------------------------------------------------------

    def hold(self, arm: str) -> None:
        """Hold `arm`: until it is released, the simulation waits for this node whenever the arm has no action.

        Holding an arm this node already holds does nothing. Raises BodyViolation for an arm that is not the
        body's, and ArmHeld when another node of this run holds it; a holder from another run counts as nobody.
        """
        self._acting()
        self._own_arm(arm)
        with ActionFile.edit(self.folder) as action_file:
            entry = action_file.arm(arm)
            self._refuse_if_held(arm, entry)
            entry.holder = Holder(self.run, self.node)

    def release(self, arm: str) -> None:
        """Let `arm` go once this node will send it nothing more; the simulation stops waiting for it.

        Releasing an arm nobody holds does nothing. Raises BodyViolation for an arm that is not the body's,
        and ArmHeld when another node of this run holds it.
        """
        self._acting()
        self._own_arm(arm)
        with ActionFile.edit(self.folder) as action_file:
            entry = action_file.arm(arm)
            self._refuse_if_held(arm, entry)
            entry.holder = None

    def send_action(self, actions: Mapping[str, Mapping[str, Any]]) -> dict[str, str]:
        """Send actions, {arm: {"action_type": ..., "parameters": {...}}}; "parameters" may be left out.

        Actions sent together start with the same tick. Returns {arm: action id}. Nothing at all is sent
        when one of the arms or action types is not the body's (BodyViolation), when one of the arms is held
        by another node of this run (ArmHeld) or still has an action of this run that has not ended (ArmBusy).
        An unfinished action another run left is replaced.
        """
        self._acting()
        for arm, action in actions.items():
            self._own_arm(arm)
            self._own_action(action["action_type"])
        ids: dict[str, str] = {}
        with ActionFile.edit(self.folder) as action_file:
            for arm, action in actions.items():
                entry = action_file.arm(arm)
                self._refuse_if_held(arm, entry)
                self._refuse_if_busy(arm, entry)
                ids[arm] = new_id()
                entry.action = Action(id=ids[arm], run=self.run, action_type=action["action_type"],
                                      parameters=dict(action.get("parameters", {})))
        return ids

    # -- the rules ---------------------------------------------------------------------

    def _acting(self) -> None:
        if self.run is None or self.node is None:
            raise RobotError(f"acting on body {self.body!r} needs to know who acts: make its client with a run and a node")

    def _own_arm(self, arm: str) -> None:
        if arm not in self._arms:
            raise BodyViolation(f"{arm!r} is not an arm of body {self.body!r}; its arms are {list(self._arms)}")

    def _own_action(self, action_type: str) -> None:
        if action_type not in self._actions:
            raise BodyViolation(f"body {self.body!r} may not send {action_type!r}; its action types are {list(self._actions)}")

    def _refuse_if_held(self, name: str, arm: Arm) -> None:
        holder = arm.holder
        if holder is not None and holder.run == self.run and holder.node != self.node:
            raise ArmHeld(f"{name} is held by {holder.node!r}")

    def _refuse_if_busy(self, name: str, arm: Arm) -> None:
        action = arm.action
        if action is not None and action.unfinished and action.run == self.run:
            raise ArmBusy(f"{name} still has action {action.id} ({action.status})")
