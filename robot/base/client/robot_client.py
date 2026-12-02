"""`RobotClient`: one body of the robot, as whoever uses it sees it, through the conversation's robot folder.

A client is made for one body and reads and writes that body's folder only: what the body is, its state and
observations (poses in its own frame), and its arms' actions. What it hands back is what was asked for, never
where it lies: an observation's images and depth images come as absolute paths of files, which are never
rewritten. `locate_pixels` turns pixels of one of those images into points of the body's frame, with the depth
and the camera's matrices of the same snapshot; `preview_grasp` projects a target grasp pose and gripper
opening back onto one of those images and checks depth clearance. `body_names` says which bodies there are.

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

import math
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from robot.base.errors import ArmBusy, ArmHeld, BodyViolation, RobotError
from robot.base.protocol.actions import Action, ActionFile, Arm, Holder, new_id
from robot.base.protocol.fileio import read_json
from robot.base.protocol.frames import pose_matrix
from robot.base.protocol.paths import body_dir, body_path, observation_path, robot_dir, snapshot_tick, state_path

# How far around a located pixel, in pixels, the nearest and farthest depth are looked for.
EDGE_RADIUS = 3
# Camera-frame depth tolerance (metres) within which a projected point counts as on the observed surface.
SURFACE_TOLERANCE = 0.015
# Minimum camera-frame z (metres) accepted for perspective projection and near-plane clipping.
_NEAR_Z = 1e-3
# Gripper wireframe geometry in the end-effector frame (metres), matching ARX X5 finger dimensions.
_FINGER_TIP_X = 0.015
_FINGER_BASE_X = -0.045
_WRIST_X = -0.095
_MAX_HALF_GAP = 0.04
_AXIS_LENGTH = 0.05
# Wireframe segments as (segment_name, start_keypoint, end_keypoint, kind).
_GRIPPER_SEGMENTS: tuple[tuple[str, str, str, str], ...] = (
    ("wrist_stem", "wrist", "palm", "gripper"),
    ("palm", "left_base", "right_base", "gripper"),
    ("left_finger", "left_base", "left_tip", "gripper"),
    ("right_finger", "right_base", "right_tip", "gripper"),
    ("axis_x", "grasp_center", "axis_x", "axis_x"),
    ("axis_y", "grasp_center", "axis_y", "axis_y"),
    ("axis_z", "grasp_center", "axis_z", "axis_z"),
)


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
        self.folder = body_dir(robot_dir(self.session_dir), body)
        record = read_json(body_path(self.folder))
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
        camera, tick, entry = self._snapshot_camera(image)
        if entry["depth"] is None:
            raise RobotError(f"camera {camera!r} measures no depth")
        with np.load(entry["depth"]) as archive:
            depth = archive["depth"]
        (fx, _, cx), (_, fy, cy), _ = entry["intrinsics"]
        extrinsics = np.asarray(entry["extrinsics"], dtype=float)
        height, width = depth.shape
        points = []
        for u, v in pixels:
            if not (0 <= u <= width - 1 and 0 <= v <= height - 1):
                raise RobotError(f"pixel {[u, v]} is outside the {width}x{height} image of {camera!r}")
            d, depth_around = _sample_depth(depth, u, v)
            point = (extrinsics @ [(u - cx) * d / fx, (v - cy) * d / fy, d, 1.0])[:3].tolist() if d is not None else None
            points.append({"pixel": [u, v], "point": point, "depth": d, "depth_around": depth_around})
        return {"camera": camera, "points": points}

    def preview_grasp(
        self,
        image: Path | str,
        pose: Sequence[float],
        gripper: float = 1.0,
    ) -> dict[str, Any]:
        """Project a target end-effector grasp `pose` and `gripper` opening onto a snapshot's camera image.

        `image` is the image's absolute path, as `read_observation` gives it; `pose` is `[x, y, z, qw, qx, qy, qz]`
        in the body's frame (metres), and `gripper` is in `[0, 1]` (1 = fully open). Using the camera's
        intrinsics, extrinsics and depth from that same snapshot, projects the grasp center, local XYZ axes and
        parallel-jaw wireframe into image pixels and checks depth clearance (`observed_depth - expected_depth`)
        at each keypoint.

        Raises RobotError when `image` is not a camera image of this body's snapshots, or when `pose` or
        `gripper` is invalid.
        """
        target_pose = _validated_pose(pose)
        opening = _validated_gripper(gripper)
        camera, tick, entry = self._snapshot_camera(image)
        depth: np.ndarray | None = None
        if entry["depth"] is not None:
            with np.load(entry["depth"]) as archive:
                depth = archive["depth"]
            image_size = (int(depth.shape[1]), int(depth.shape[0]))
        else:
            with Image.open(entry["image"]) as opened:
                image_size = opened.size
        (fx, _, cx), (_, fy, cy), _ = entry["intrinsics"]
        cam_from_ee = np.linalg.inv(np.asarray(entry["extrinsics"], dtype=float)) @ pose_matrix(target_pose)
        half_gap = _MAX_HALF_GAP * opening
        local_points = {
            "grasp_center": (0.0, 0.0, 0.0),
            "axis_x": (_AXIS_LENGTH, 0.0, 0.0),
            "axis_y": (0.0, _AXIS_LENGTH, 0.0),
            "axis_z": (0.0, 0.0, _AXIS_LENGTH),
            "left_tip": (_FINGER_TIP_X, half_gap, 0.0),
            "left_base": (_FINGER_BASE_X, half_gap, 0.0),
            "right_tip": (_FINGER_TIP_X, -half_gap, 0.0),
            "right_base": (_FINGER_BASE_X, -half_gap, 0.0),
            "palm": (_FINGER_BASE_X, 0.0, 0.0),
            "wrist": (_WRIST_X, 0.0, 0.0),
        }
        cam_points: dict[str, np.ndarray] = {}
        keypoints: dict[str, dict[str, Any]] = {}
        for name, point in local_points.items():
            p_cam = (cam_from_ee @ [point[0], point[1], point[2], 1.0])[:3]
            cam_points[name] = p_cam
            keypoints[name] = _evaluate_keypoint(p_cam, fx, fy, cx, cy, image_size, depth)
        segments: list[dict[str, Any]] = []
        for name, start_name, end_name, kind in _GRIPPER_SEGMENTS:
            projected = _project_segment(cam_points[start_name], cam_points[end_name], fx, fy, cx, cy)
            if projected is None:
                continue
            start_uv, end_uv = projected
            occluded = (
                keypoints[start_name]["status"] == "occluded"
                or keypoints[end_name]["status"] == "occluded"
            )
            segments.append({
                "name": name,
                "kind": kind,
                "start": start_uv,
                "end": end_uv,
                "occluded": occluded,
            })
        target = keypoints["grasp_center"]
        width, height = image_size
        in_frame = target["pixel"] is not None and (
            0 <= target["pixel"][0] <= width - 1 and 0 <= target["pixel"][1] <= height - 1
        )
        return {
            "camera": camera,
            "tick": tick,
            "pose": target_pose,
            "gripper": opening,
            "depth_available": depth is not None,
            "image_size": [width, height],
            "in_frame": in_frame,
            "target": target,
            "keypoints": keypoints,
            "segments": segments,
        }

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

    def _snapshot_camera(self, image: Path | str) -> tuple[str, int, dict[str, Any]]:
        """The camera name, tick and observation entry for a snapshot image path of this body."""
        path = Path(image).resolve()
        tick = snapshot_tick(self.folder, path)
        observation = self.read_observation(tick) if tick is not None else None
        cameras = observation["cameras"] if observation is not None else {}
        camera = next((name for name, entry in cameras.items() if entry["image"] == str(path)), None)
        if camera is None or tick is None:
            raise RobotError(f"{image} is not a camera image of body {self.body!r}; give one as read_observation gives it")
        return camera, tick, cameras[camera]


def _validated_pose(pose: Sequence[float]) -> list[float]:
    if isinstance(pose, (str, bytes)) or not isinstance(pose, Sequence) and not isinstance(pose, np.ndarray):
        raise RobotError(f"pose must be a sequence of 7 finite numbers [x, y, z, qw, qx, qy, qz], got {pose!r}")
    values: list[float] = []
    for item in pose:
        if isinstance(item, bool):
            raise RobotError(f"pose must contain finite numbers, got {pose!r}")
        try:
            number = float(item)
        except (TypeError, ValueError):
            raise RobotError(f"pose must contain finite numbers, got {pose!r}") from None
        if not math.isfinite(number):
            raise RobotError(f"pose must contain finite numbers, got {pose!r}")
        values.append(number)
    if len(values) != 7:
        raise RobotError(f"pose must be 7 finite numbers [x, y, z, qw, qx, qy, qz], got {list(pose)!r}")
    if math.sqrt(sum(item * item for item in values[3:])) <= 1e-6:
        raise RobotError(f"pose quaternion {values[3:]!r} must have non-zero norm")
    return values


def _validated_gripper(gripper: float) -> float:
    if isinstance(gripper, (bool, str, bytes)):
        raise RobotError(f"gripper must be a number in [0, 1], got {gripper!r}")
    try:
        opening = float(gripper)
    except (TypeError, ValueError):
        raise RobotError(f"gripper must be a number in [0, 1], got {gripper!r}") from None
    if not (math.isfinite(opening) and 0.0 <= opening <= 1.0):
        raise RobotError(f"gripper must be in [0, 1], got {gripper!r}")
    return opening


def _sample_depth(depth: np.ndarray, u: float, v: float) -> tuple[float | None, list[float] | None]:
    """Depth at `(u, v)` and `[min, max]` finite depths within `EDGE_RADIUS` pixels."""
    column, row = round(u), round(v)
    d = float(depth[row, column])
    around = depth[max(row - EDGE_RADIUS, 0):row + EDGE_RADIUS + 1,
                   max(column - EDGE_RADIUS, 0):column + EDGE_RADIUS + 1]
    around = around[np.isfinite(around)]
    return (d if np.isfinite(d) else None), ([float(around.min()), float(around.max())] if around.size else None)


def _evaluate_keypoint(
    p_cam: np.ndarray,
    fx: float,
    fy: float,
    cx: float,
    cy: float,
    image_size: tuple[int, int],
    depth: np.ndarray | None,
) -> dict[str, Any]:
    """Project one camera-frame 3D point and compare its depth against `depth` when available."""
    xc, yc, zc = (float(p_cam[0]), float(p_cam[1]), float(p_cam[2]))
    if zc <= _NEAR_Z:
        return {
            "pixel": None,
            "camera_point": [xc, yc, zc],
            "expected_depth": None,
            "observed_depth": None,
            "depth_around": None,
            "clearance": None,
            "status": "behind_camera",
        }
    u = float(fx * xc / zc + cx)
    v = float(fy * yc / zc + cy)
    width, height = image_size
    observed_depth: float | None = None
    depth_around: list[float] | None = None
    clearance: float | None = None
    if not (0 <= u <= width - 1 and 0 <= v <= height - 1):
        status = "outside"
    elif depth is None:
        status = "unknown"
    else:
        observed_depth, depth_around = _sample_depth(depth, u, v)
        if observed_depth is None:
            status = "unknown"
        else:
            clearance = observed_depth - zc
            status = (
                "clear" if clearance > SURFACE_TOLERANCE
                else "occluded" if clearance < -SURFACE_TOLERANCE
                else "on_surface"
            )
    return {
        "pixel": [u, v],
        "camera_point": [xc, yc, zc],
        "expected_depth": zc,
        "observed_depth": observed_depth,
        "depth_around": depth_around,
        "clearance": clearance,
        "status": status,
    }


def _project_segment(
    p0: np.ndarray,
    p1: np.ndarray,
    fx: float,
    fy: float,
    cx: float,
    cy: float,
) -> tuple[list[float], list[float]] | None:
    """Project a camera-frame 3D segment to pixel coordinates, clipping at `_NEAR_Z`."""
    z0, z1 = float(p0[2]), float(p1[2])
    if z0 <= _NEAR_Z and z1 <= _NEAR_Z:
        return None
    q0, q1 = p0.astype(float), p1.astype(float)
    if z0 < _NEAR_Z:
        t = (_NEAR_Z - z0) / (z1 - z0)
        q0 = q0 + t * (q1 - q0)
    elif z1 < _NEAR_Z:
        t = (_NEAR_Z - z1) / (z0 - z1)
        q1 = q1 + t * (q0 - q1)
    start = [float(fx * q0[0] / q0[2] + cx), float(fy * q0[1] / q0[2] + cy)]
    end = [float(fx * q1[0] / q1[2] + cx), float(fy * q1[1] / q1[2] + cy)]
    return start, end
