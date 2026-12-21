"""The calculations behind `action_comparison`: what an executed action changed, from two snapshots.

The arm part is exact: positions and rotations come from the two states, and reach is the residual to the target
the action record names. Pose targets are understood for `move_ee`, for the twelve RoboDojo `ego_*` actions (their
target is derived from the measured pose before the action), and for `go_home` (all joints at zero, the RoboDojo
HOME). Joint targets come from `move_joints`. Gripper targets come from `gripper` parameters and `set_gripper`.

The scene part is deliberately coarse. It compares one camera view whose extrinsics did not change between the
ticks, fuses RGB and depth differences, and estimates displacement by optical flow on pixels where the old depth
surface disappeared. It segments nothing and does not know which pixels are an object: a moving gripper, its
shadow, another object and occlusion can all enter the result.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import cv2
import numpy as np
from PIL import Image

from emerge.tools_library import rounded
from robot.base.protocol.frames import matrix_pose, pose_matrix

# An RGB channel must change by more than this many 8-bit levels.
_RGB_CHANGE = 24
# A measured depth must change by more than this, in metres.
_DEPTH_CHANGE = 0.015
# Smaller changed regions than this are treated as noise.
_MIN_CHANGED_PIXELS = 12
# The fewest disappeared old-depth-surface pixels from which optical flow gives a displacement estimate.
_MIN_SHIFT_PIXELS = 4
# A closing command must have moved the measured opening at least this much to say the fingers stopped on something.
_GRIPPER_MOVE = 0.01

# The twelve RoboDojo relative actions: parameter, local axis, sign. The driver defines these in EGO.
_EGO = {
    "ego_move_forward": ("cm", 0, 1),
    "ego_move_backward": ("cm", 0, -1),
    "ego_move_left": ("cm", 1, 1),
    "ego_move_right": ("cm", 1, -1),
    "ego_move_up": ("cm", 2, 1),
    "ego_move_down": ("cm", 2, -1),
    "ego_turn_left": ("degrees", 2, 1),
    "ego_turn_right": ("degrees", 2, -1),
    "ego_tilt_up": ("degrees", 1, -1),
    "ego_tilt_down": ("degrees", 1, 1),
    "ego_twist_left": ("degrees", 0, -1),
    "ego_twist_right": ("degrees", 0, 1),
}


@dataclass(frozen=True, slots=True)
class ComparisonSettings:
    """The tolerances and calibration facts that turn measurements into plain statements."""

    position_tolerance_cm: float = 0.5
    angle_tolerance_deg: float = 1.0
    # RoboDojo's X5 closes on nothing at about 0.19; this leaves room for its variation between fingers and runs.
    empty_gripper_max: float = 0.25


@dataclass(frozen=True, slots=True)
class ArmChange:
    """One arm's commanded action and the difference between its states before and after that action."""

    arm: str
    before_pose: tuple[float, ...]
    after_pose: tuple[float, ...]
    moved_vector_cm: tuple[float, float, float]
    moved_cm: float
    turned_deg: float
    before_opening: float
    after_opening: float
    action_id: str
    action_type: str
    action_status: str
    action_result: str
    target_kind: Literal["pose", "joints", "gripper"] | None
    position_error_cm: float | None
    orientation_error_deg: float | None
    joint_error_deg: float | None
    gripper_target: float | None
    reached: bool | None
    grasp_hint: Literal["empty", "holding", "not_tested"]


@dataclass(frozen=True, slots=True)
class SceneChange:
    """What changed in one fixed camera view: a coarse RGB-D difference, not an object segmentation."""

    camera: str | None
    kind: Literal["depth", "image", "unavailable"]
    changed_pixels: int = 0
    total_pixels: int = 0
    box: tuple[int, int, int, int] | None = None
    displacement_cm: float | None = None
    displacement_vector_cm: tuple[float, float, float] | None = None
    old_point: tuple[float, float, float] | None = None
    new_point: tuple[float, float, float] | None = None
    note: str | None = None


@dataclass(frozen=True, slots=True)
class Comparison:
    """Before and after snapshots of one requester's actions, with measurements for its arms and the scene."""

    body: str
    requester: str
    run: str
    before_tick: int
    after_tick: int
    arms: tuple[ArmChange, ...]
    scene: SceneChange


def compare_snapshots(
    body: str,
    records: Sequence[Mapping[str, Any]],
    before_state: Mapping[str, Any],
    after_state: Mapping[str, Any],
    before_observation: Mapping[str, Any],
    after_observation: Mapping[str, Any],
    body_record: Mapping[str, Any],
    settings: ComparisonSettings = ComparisonSettings(),
) -> Comparison:
    """Compare the snapshots around one requester's actions in `records`, which share a run and a tick pair."""
    if not records:
        raise ValueError("an action comparison needs at least one action record")
    requester, run = str(records[0]["node"]), str(records[0]["run"])
    before_tick, after_tick = int(records[0]["before_tick"]), int(records[0]["after_tick"])
    if any(
        (record.get("node"), record.get("run"), record.get("before_tick"), record.get("after_tick"))
        != (requester, run, before_tick, after_tick)
        for record in records
    ):
        raise ValueError("the records of one comparison must share a requester, run and tick pair")
    arms: list[ArmChange] = []
    before_arms, after_arms = before_state["arms"], after_state["arms"]
    for record in records:
        arm = str(record["arm"])
        before_arm, after_arm = before_arms[arm], after_arms[arm]
        arms.append(_compare_arm(arm, before_arm, after_arm, record, settings))
    scene = _compare_scene(before_observation, after_observation, body_record)
    return Comparison(body, requester, run, before_tick, after_tick, tuple(arms), scene)


def describe(comparison: Comparison, settings: ComparisonSettings = ComparisonSettings()) -> str:
    """The short text sent with the image: measured motion, reach, gripper reading and coarse scene change."""
    lines = [
        (
            f"[Action comparison] body {comparison.body!r}, tick {comparison.before_tick} -> "
            f"{comparison.after_tick}; actions sent by {comparison.requester!r} in run {comparison.run!r}."
        )
    ]
    for arm in comparison.arms:
        result = f": {arm.action_result!r}" if arm.action_result else ""
        line = (
            f"- {arm.arm}: {arm.action_type} ({arm.action_status}{result}); moved {arm.moved_cm:.2f} cm "
            f"(body-frame vector {_vector(arm.moved_vector_cm)} cm), turned {arm.turned_deg:.2f} deg."
        )
        if arm.target_kind == "pose":
            line += (
                f" Pose-target error {arm.position_error_cm:.2f} cm and {arm.orientation_error_deg:.2f} deg: "
                f"{'reached' if arm.reached else 'not reached'} within {settings.position_tolerance_cm:g} cm / "
                f"{settings.angle_tolerance_deg:g} deg."
            )
        elif arm.target_kind == "joints":
            line += (
                f" Target-joint error at most {arm.joint_error_deg:.2f} deg: "
                f"{'reached' if arm.reached else 'not reached'} within {settings.angle_tolerance_deg:g} deg."
            )
        elif arm.target_kind == "gripper":
            line += f" Gripper target {arm.gripper_target:.3f}; no arm pose or joint target in this action."
        else:
            line += " No arm pose or joint target can be derived from this action record."
        line += f" Gripper opening {arm.before_opening:.3f} -> {arm.after_opening:.3f}"
        if arm.grasp_hint == "empty":
            line += (
                f": closed on nothing (empty), at or below the empty-close maximum {settings.empty_gripper_max:g}."
            )
        elif arm.grasp_hint == "holding":
            line += (
                f": above the empty-close maximum {settings.empty_gripper_max:g}, so the fingers probably stopped "
                "on something: likely holding or touching it (not empty)."
            )
        else:
            line += ": no empty-close test for this action."
        lines.append(line)
    lines.append(_describe_scene(comparison.scene))
    return "\n".join(lines)


def comparison_data(comparison: Comparison) -> dict[str, Any]:
    """The JSON-ready structured form sent alongside the text and its image reference."""
    arms = [
        {
            "arm": arm.arm,
            "action": {
                "id": arm.action_id,
                "type": arm.action_type,
                "status": arm.action_status,
                "result": arm.action_result,
            },
            "moved_cm": arm.moved_cm,
            "moved_vector_cm": arm.moved_vector_cm,
            "turned_deg": arm.turned_deg,
            "opening_before": arm.before_opening,
            "opening_after": arm.after_opening,
            "target_kind": arm.target_kind,
            "position_error_cm": arm.position_error_cm,
            "orientation_error_deg": arm.orientation_error_deg,
            "joint_error_deg": arm.joint_error_deg,
            "gripper_target": arm.gripper_target,
            "reached": arm.reached,
            "grasp_hint": arm.grasp_hint,
        }
        for arm in comparison.arms
    ]
    scene = comparison.scene
    return rounded({
        "body": comparison.body,
        "requester": comparison.requester,
        "run": comparison.run,
        "before_tick": comparison.before_tick,
        "after_tick": comparison.after_tick,
        "arms": arms,
        "scene": {
            "camera": scene.camera,
            "kind": scene.kind,
            "changed_pixels": scene.changed_pixels,
            "changed_fraction": scene.changed_pixels / scene.total_pixels if scene.total_pixels else None,
            "box": scene.box,
            "displacement_cm": scene.displacement_cm,
            "displacement_vector_cm": scene.displacement_vector_cm,
            "note": scene.note,
        },
    })


def _compare_arm(
    arm: str,
    before_arm: Mapping[str, Any],
    after_arm: Mapping[str, Any],
    record: Mapping[str, Any],
    settings: ComparisonSettings,
) -> ArmChange:
    before_pose = tuple(float(value) for value in before_arm["ee_pose"])
    after_pose = tuple(float(value) for value in after_arm["ee_pose"])
    before_matrix, after_matrix = pose_matrix(before_pose), pose_matrix(after_pose)
    moved = after_matrix[:3, 3] - before_matrix[:3, 3]
    before_opening, after_opening = float(before_arm["gripper"]), float(after_arm["gripper"])
    action_type = str(record.get("action_type", ""))
    action_status = str(record.get("status", ""))
    parameters = record.get("parameters") or {}
    pose_target = _pose_target(action_type, parameters, before_pose)
    joint_target = _joint_target(action_type, parameters, before_arm.get("joint_positions"))
    gripper_target = _gripper_target(action_type, parameters)

    position_error_cm, orientation_error_deg = None, None
    joint_error_deg = None
    reached: bool | None = None
    target_kind: Literal["pose", "joints", "gripper"] | None = None
    if pose_target is not None:
        target = pose_matrix(pose_target)
        position_error_cm = float(np.linalg.norm(target[:3, 3] - after_matrix[:3, 3]) * 100)
        orientation_error_deg = _turn_deg(target[:3, :3], after_matrix[:3, :3])
        reached = (
            position_error_cm <= settings.position_tolerance_cm
            and orientation_error_deg <= settings.angle_tolerance_deg
        )
        target_kind = "pose"
    elif joint_target is not None:
        if len(joint_target) != len(after_arm["joint_positions"]):
            joint_target = None
        else:
            joint_error_deg = math.degrees(
                max(abs(after - target) for after, target in zip(after_arm["joint_positions"], joint_target))
            )
            reached = joint_error_deg <= settings.angle_tolerance_deg
            target_kind = "joints"
    elif gripper_target is not None:
        target_kind = "gripper"

    closing = (
        action_status == "completed"
        and gripper_target is not None
        and gripper_target <= settings.empty_gripper_max
        and before_opening > settings.empty_gripper_max
        and after_opening < before_opening - _GRIPPER_MOVE
    )
    if closing:
        grasp_hint: Literal["empty", "holding", "not_tested"] = (
            "empty" if after_opening <= settings.empty_gripper_max else "holding"
        )
    else:
        grasp_hint = "not_tested"
    return ArmChange(
        arm=arm,
        before_pose=before_pose,
        after_pose=after_pose,
        moved_vector_cm=tuple(float(value * 100) for value in moved),
        moved_cm=float(np.linalg.norm(moved) * 100),
        turned_deg=_turn_deg(before_matrix[:3, :3], after_matrix[:3, :3]),
        before_opening=before_opening,
        after_opening=after_opening,
        action_id=str(record.get("id", "")),
        action_type=action_type,
        action_status=action_status,
        action_result=str(record.get("result", "")),
        target_kind=target_kind,
        position_error_cm=position_error_cm,
        orientation_error_deg=orientation_error_deg,
        joint_error_deg=joint_error_deg,
        gripper_target=gripper_target,
        reached=reached,
        grasp_hint=grasp_hint,
    )


def _pose_target(
    action_type: str, parameters: Mapping[str, Any], before_pose: tuple[float, ...]
) -> tuple[float, ...] | None:
    if action_type == "move_ee":
        return _numbers(parameters.get("pose"), 7)
    if action_type not in _EGO:
        return None
    parameter, axis, sign = _EGO[action_type]
    amount = _numbers(parameters.get(parameter), 1)
    if amount is None or amount[0] <= 0:
        return None
    before = pose_matrix(before_pose)
    after = before.copy()
    if parameter == "cm":
        after[:3, 3] += before[:3, axis] * sign * amount[0] / 100
    else:
        local = np.eye(4)
        local[:3, :3] = _axis_rotation(axis, math.radians(sign * amount[0]))
        after = before @ local
    return tuple(matrix_pose(after))


def _joint_target(
    action_type: str, parameters: Mapping[str, Any], before_joints: Any
) -> tuple[float, ...] | None:
    if action_type == "move_joints":
        return _numbers(parameters.get("joints"))
    if action_type == "go_home" and isinstance(before_joints, (list, tuple)):
        return (0.0,) * len(before_joints)
    return None


def _gripper_target(action_type: str, parameters: Mapping[str, Any]) -> float | None:
    if action_type == "go_home" and parameters.get("open_gripper", True) is True:
        return 1.0
    if action_type not in ("set_gripper", "move_joints", "move_ee"):
        return None
    if action_type != "set_gripper" and "gripper" not in parameters:
        return None
    target = _numbers(parameters.get("gripper"), 1)
    return target[0] if target is not None and 0.0 <= target[0] <= 1.0 else None


def _numbers(value: Any, count: int | None = None) -> tuple[float, ...] | None:
    if count == 1 and isinstance(value, (int, float)) and not isinstance(value, bool):
        return (float(value),) if math.isfinite(float(value)) else None
    if not isinstance(value, (list, tuple)) or (count is not None and len(value) != count):
        return None
    if not all(
        isinstance(item, (int, float)) and not isinstance(item, bool) and math.isfinite(float(item)) for item in value
    ):
        return None
    return tuple(float(item) for item in value)


def _axis_rotation(axis: int, angle: float) -> np.ndarray:
    cross = np.zeros((3, 3))
    vectors = (
        ([0.0, 0.0, 0.0], [0.0, 0.0, -1.0], [0.0, 1.0, 0.0]),
        ([0.0, 0.0, 1.0], [0.0, 0.0, 0.0], [-1.0, 0.0, 0.0]),
        ([0.0, -1.0, 0.0], [1.0, 0.0, 0.0], [0.0, 0.0, 0.0]),
    )
    cross[:] = vectors[axis]
    return np.eye(3) + math.sin(angle) * cross + (1 - math.cos(angle)) * (cross @ cross)


def _turn_deg(first: np.ndarray, second: np.ndarray) -> float:
    """The shortest rotation angle from `first` to `second`, in degrees."""
    cosine = float(np.clip((np.trace(first.T @ second) - 1) / 2, -1.0, 1.0))
    return math.degrees(math.acos(cosine))


def _compare_scene(
    before_observation: Mapping[str, Any], after_observation: Mapping[str, Any], body_record: Mapping[str, Any]
) -> SceneChange:
    before_cameras, after_cameras = before_observation["cameras"], after_observation["cameras"]
    common = sorted(set(before_cameras) & set(after_cameras))
    if not common:
        return SceneChange(None, "unavailable", note="no camera is present at both ticks")

    def rank(name: str) -> tuple[bool, bool, bool]:
        before, after = before_cameras[name], after_cameras[name]
        same_view = _same_array(before["extrinsics"], after["extrinsics"]) and _same_array(
            before["intrinsics"], after["intrinsics"]
        )
        words = str(body_record.get("cameras", {}).get(name, "")).lower()
        return same_view, bool(before.get("depth") and after.get("depth")), "on the wrist" not in words

    name = max(common, key=lambda candidate: (rank(candidate), candidate))
    before, after = before_cameras[name], after_cameras[name]
    if not _same_array(before["extrinsics"], after["extrinsics"]) or not _same_array(
        before["intrinsics"], after["intrinsics"]
    ):
        return SceneChange(
            name, "unavailable", note=f"camera {name!r} moved or changed its optics between the ticks"
        )
    with Image.open(before["image"]) as image:
        before_rgb = np.asarray(image.convert("RGB"))
    with Image.open(after["image"]) as image:
        after_rgb = np.asarray(image.convert("RGB"))
    if before_rgb.shape != after_rgb.shape:
        return SceneChange(name, "unavailable", note=f"camera {name!r} changed image size between the ticks")
    has_depth = bool(before.get("depth") and after.get("depth"))
    if has_depth:
        with np.load(before["depth"]) as archive:
            before_depth = np.asarray(archive["depth"], dtype=float)
        with np.load(after["depth"]) as archive:
            after_depth = np.asarray(archive["depth"], dtype=float)
        if before_depth.shape != before_rgb.shape[:2] or after_depth.shape != after_rgb.shape[:2]:
            return SceneChange(name, "unavailable", note=f"camera {name!r} has depth of a different shape")
        both = np.isfinite(before_depth) & np.isfinite(after_depth)
        rgb_levels = np.max(np.abs(after_rgb.astype(np.int16) - before_rgb.astype(np.int16)), axis=2)
        rgb_changed = rgb_levels > _RGB_CHANGE
        delta = after_depth - before_depth
        depth_changed = both & (np.abs(delta) > _DEPTH_CHANGE)
        changed = depth_changed | rgb_changed
        kind: Literal["depth", "image"] = "depth"
    else:
        before_depth = after_depth = None
        both = None
        rgb_levels = np.max(np.abs(after_rgb.astype(np.int16) - before_rgb.astype(np.int16)), axis=2)
        changed = rgb_levels > _RGB_CHANGE
        kind = "image"
    cleaned = _clean_mask(changed)
    total = int(cleaned.size)
    changed_pixels = int(cleaned.sum())
    box: tuple[int, int, int, int] | None = None
    rows, columns = np.nonzero(cleaned)
    if len(rows):
        box = (int(columns.min()), int(rows.min()), int(columns.max()) + 1, int(rows.max()) + 1)
    displacement_cm = displacement_vector_cm = old_point = new_point = None
    if kind == "depth" and changed_pixels and before_depth is not None and after_depth is not None and both is not None:
        shift = _flow_shift(
            before_rgb,
            after_rgb,
            before_depth,
            after_depth,
            both,
            after_depth - before_depth,
            cleaned.astype(bool),
            before,
            after,
        )
        if shift is not None:
            displacement_vector_cm, before_move, after_move = shift
            displacement_cm = float(np.linalg.norm(displacement_vector_cm))
            old_point, new_point = before_move, after_move
    return SceneChange(
        camera=name,
        kind=kind,
        changed_pixels=changed_pixels,
        total_pixels=total,
        box=box,
        displacement_cm=displacement_cm,
        displacement_vector_cm=displacement_vector_cm,
        old_point=old_point,
        new_point=new_point,
    )


def _same_array(first: Any, second: Any) -> bool:
    return np.allclose(np.asarray(first, dtype=float), np.asarray(second, dtype=float), rtol=0.0, atol=1e-6)


def _clean_mask(mask: np.ndarray) -> np.ndarray:
    binary = mask.astype(np.uint8)
    if not binary.any():
        return binary
    kernel = np.ones((3, 3), np.uint8)
    binary = cv2.morphologyEx(binary, cv2.MORPH_OPEN, kernel)
    binary = cv2.morphologyEx(binary, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    if int(binary.sum()) < _MIN_CHANGED_PIXELS:
        return np.zeros_like(binary)
    return binary


def _flow_shift(
    before_rgb: np.ndarray,
    after_rgb: np.ndarray,
    before_depth: np.ndarray,
    after_depth: np.ndarray,
    measured: np.ndarray,
    difference: np.ndarray,
    changed: np.ndarray,
    before: Mapping[str, Any],
    after: Mapping[str, Any],
) -> tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]] | None:
    """Median body-frame displacement of old depth surfaces from forward optical flow, in cm, and arrow ends."""
    gray_before = cv2.cvtColor(before_rgb, cv2.COLOR_RGB2GRAY)
    gray_after = cv2.cvtColor(after_rgb, cv2.COLOR_RGB2GRAY)
    flow = cv2.calcOpticalFlowFarneback(gray_before, gray_after, None, 0.5, 3, 15, 3, 5, 1.2, 0)
    # Surfaces that were here before and are farther or absent after: the old thing whose motion flow can follow.
    leaving = changed & measured & (difference > _DEPTH_CHANGE)
    rows, columns = np.nonzero(leaving)
    if len(rows) < _MIN_SHIFT_PIXELS:
        return None
    forward_u = columns.astype(float) + flow[rows, columns, 0]
    forward_v = rows.astype(float) + flow[rows, columns, 1]
    height, width = before_depth.shape
    inside = (forward_u >= 0) & (forward_u <= width - 1) & (forward_v >= 0) & (forward_v <= height - 1)
    rows, columns, forward_u, forward_v = rows[inside], columns[inside], forward_u[inside], forward_v[inside]
    nearest_u = np.rint(forward_u).astype(int)
    nearest_v = np.rint(forward_v).astype(int)
    old_depth = before_depth[rows, columns]
    new_depth = after_depth[nearest_v, nearest_u]
    valid = np.isfinite(old_depth) & np.isfinite(new_depth)
    if int(valid.sum()) < _MIN_SHIFT_PIXELS:
        return None
    first = _body_points(columns[valid].astype(float), rows[valid].astype(float), old_depth[valid], before)
    second = _body_points(forward_u[valid], forward_v[valid], new_depth[valid], after)
    vectors = second - first
    vector_m = np.median(vectors, axis=0)
    vector_cm = vector_m * 100
    if float(np.linalg.norm(vector_cm)) < 0.05:
        return None
    before_move = first.mean(axis=0)
    after_move = before_move + vector_m
    return (
        tuple(float(value) for value in vector_cm),
        tuple(float(value) for value in before_move),
        tuple(float(value) for value in after_move),
    )


def _body_points(
    columns: np.ndarray, rows: np.ndarray, z: np.ndarray, camera: Mapping[str, Any]
) -> np.ndarray:
    intrinsics = np.asarray(camera["intrinsics"], dtype=float)
    x = (columns - intrinsics[0, 2]) * z / intrinsics[0, 0]
    y = (rows - intrinsics[1, 2]) * z / intrinsics[1, 1]
    camera_points = np.column_stack((x, y, z))
    extrinsics = np.asarray(camera["extrinsics"], dtype=float)
    return camera_points @ extrinsics[:3, :3].T + extrinsics[:3, 3]


def _vector(values: Sequence[float]) -> str:
    return "[" + ", ".join(f"{value:+.2f}" for value in values) + "]"


def _describe_scene(scene: SceneChange) -> str:
    if scene.kind == "unavailable":
        return f"Scene: not compared ({scene.note})."
    method = "RGB-D" if scene.kind == "depth" else "RGB only"
    if not scene.changed_pixels:
        thresholds = (
            f"depth {_DEPTH_CHANGE * 100:g} cm and RGB {_RGB_CHANGE} levels"
            if scene.kind == "depth"
            else f"RGB {_RGB_CHANGE} levels"
        )
        return (
            f"Scene/object change (coarse, camera {scene.camera!r}, {method}): none detected above {thresholds}; "
            "this screen does not prove that nothing moved."
        )
    percent = 100 * scene.changed_pixels / scene.total_pixels
    common = (
        f"Scene/object change (coarse, camera {scene.camera!r}, {method}): {scene.changed_pixels} px "
        f"({percent:.2f}%) changed, box [left, top, right, bottom] = {list(scene.box)}."
    )
    if scene.displacement_cm is not None:
        common += (
            f" Optical flow on disappeared depth surfaces estimates a median motion of {scene.displacement_cm:.2f} cm "
            f"(body-frame vector {_vector(scene.displacement_vector_cm)} cm): some scene content moved by roughly "
            "that much. This is pixel/depth evidence, not object recognition: the gripper, its shadow and occlusion "
            "may be included, so it is not proof that a particular object moved."
        )
    elif scene.kind == "depth":
        common += " No directional depth shift was large enough to estimate a displacement."
    else:
        common += " This camera has no depth, so no metric displacement is estimated."
    return common
