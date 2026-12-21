# -*- coding: utf-8 -*-
"""What changed between two snapshots of one body: arm poses, gripper closure, and changed pixels near the gripper.

The comparisons here are arithmetic on robot files and camera readings; nothing calls a model and nothing moves
the robot. Poses are [x, y, z, qw, qx, qy, qz] in the body's frame, distances are centimetres and turns degrees.
The visual check is deliberately coarse: a fixed camera's image and depth are differenced around where the arm
was and ended. It shows where the scene changed and how far depths shifted; judging what that means is left to
the operating node reading the review.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image

from emerge.nodes.grasp_preview.gripper import Gripper
from robot.base.protocol.frames import pose_matrix

# A pixel counts as changed when its largest RGB channel difference passes this, for a camera with no depth.
_COLOR_DELTA = 28
# With depth, a strong colour change counts even where depth stayed the same, e.g. a turned surface or shadow edge.
_STRONG_COLOR_DELTA = 70
# How far apart, in metres, the same pixel's depths may be before the scene at it counts as changed.
_DEPTH_DELTA = 0.012
# Changed patches smaller than this many pixels are noise or JPEG ringing.
_MIN_REGION_PIXELS = 36
# At most this many changed regions are listed and boxed; the mask still covers all kept regions.
_MAX_REGIONS = 3
# How far around the projected gripper positions the visual comparison looks, in pixels.
_FOCUS_MARGIN = 90
# How far around its projected triangles a body's own gripper is left out of the visual comparison, in pixels.
_GRIPPER_MASK_GROW = 3
# A commanded opening this much below the reading before is a closing action.
_GRIPPER_MOVE = 0.05
# How far above the closed-on-nothing reading a gripper must stop to count as holding something.
_EMPTY_CLOSE_MARGIN = 0.03
# How close a command must be to the closed-on-nothing reading for the reading to be called a grasp test.
_GRASP_COMMAND_MARGIN = 0.05
# The closed-on-nothing reading in a body's arm description, e.g. "closed on nothing it reads about 0.19".
_EMPTY_CLOSE_READING = re.compile(r"closed on nothing[^0-9]*([0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class GripperReview:
    """One arm's gripper before and after an action, and what its closing reading says."""

    before: float
    after: float
    command: float | None
    empty_reading: float | None
    closing: bool
    # True when a closing command ended above the closed-on-nothing reading, False at or below it, None when
    # the action was not a closing near that reading or the arm's description gives no closed-on-nothing value.
    holding: bool | None


@dataclass(frozen=True, slots=True)
class ArmReview:
    """One arm's state change, its latest action if new, and its target and gripper results.

    The target position and rotation errors are given only for an action whose parameters carry a commanded
    pose (such as move_ee's pose); relative moves and joint moves only have the actual change.
    """

    arm: str
    before_pose: tuple[float, ...]
    after_pose: tuple[float, ...]
    target_pose: tuple[float, ...] | None
    action: dict[str, Any] | None
    moved_cm: float
    rotated_deg: float
    target_position_error_cm: float | None
    target_rotation_error_deg: float | None
    gripper: GripperReview | None


@dataclass(frozen=True, slots=True)
class ChangeRegion:
    """One connected patch of significantly changed pixels; bounds are inclusive pixel coordinates."""

    area: int
    left: int
    top: int
    right: int
    bottom: int


@dataclass(frozen=True, slots=True)
class VisualChange:
    """A fixed camera's before/after comparison around the grippers: where pixels changed and their depth shift."""

    camera: str
    changed_pixels: int
    fraction: float
    regions: tuple[ChangeRegion, ...]
    median_depth_change_cm: float | None
    median_abs_depth_change_cm: float | None
    depth_p10_cm: float | None
    depth_p90_cm: float | None
    mask: np.ndarray | None = field(default=None, repr=False, compare=False)


def pose_distance(first: Sequence[float], second: Sequence[float]) -> tuple[float, float]:
    """Distance in centimetres and turn in degrees between two poses in the same frame."""
    moved_cm = float(np.linalg.norm(np.asarray(second[:3], dtype=float) - np.asarray(first[:3], dtype=float)) * 100.0)
    q0 = np.asarray(first[3:7], dtype=float)
    q1 = np.asarray(second[3:7], dtype=float)
    dot = abs(float(q0 @ q1) / max(float(np.linalg.norm(q0) * np.linalg.norm(q1)), 1e-12))
    rotated_deg = math.degrees(2.0 * math.acos(min(1.0, dot)))
    return moved_cm, rotated_deg


def project_point(point: Sequence[float], camera: Mapping[str, Any]) -> tuple[float, float] | None:
    """Where a point in the body's frame lands in `camera`'s image, or None when it is behind the camera."""
    to_body = np.asarray(camera["extrinsics"], dtype=float)
    in_camera = np.linalg.inv(to_body) @ np.array([point[0], point[1], point[2], 1.0], dtype=float)
    if in_camera[2] <= 1e-6:
        return None
    intrinsics = np.asarray(camera["intrinsics"], dtype=float)
    u = intrinsics[0, 0] * in_camera[0] / in_camera[2] + intrinsics[0, 2]
    v = intrinsics[1, 1] * in_camera[1] / in_camera[2] + intrinsics[1, 2]
    return float(u), float(v)


def compare_arm(
    arm: str,
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    action: Mapping[str, Any] | None,
    description: str,
) -> ArmReview:
    """Compare one arm between two snapshots, with its new action record if one ended in this transition."""
    before_pose = tuple(float(value) for value in before["ee_pose"])
    after_pose = tuple(float(value) for value in after["ee_pose"])
    moved_cm, rotated_deg = pose_distance(before_pose, after_pose)
    target_pose = _target_pose(action)
    target_position_error_cm = target_rotation_error_deg = None
    if target_pose is not None:
        target_position_error_cm, target_rotation_error_deg = pose_distance(target_pose, after_pose)
    gripper = _gripper_review(float(before["gripper"]), float(after["gripper"]), action, description)
    return ArmReview(
        arm=arm,
        before_pose=before_pose,
        after_pose=after_pose,
        target_pose=target_pose,
        action=None if action is None else dict(action),
        moved_cm=moved_cm,
        rotated_deg=rotated_deg,
        target_position_error_cm=target_position_error_cm,
        target_rotation_error_deg=target_rotation_error_deg,
        gripper=gripper,
    )


def compare_frames(
    camera: str,
    body: Mapping[str, Any],
    before_state: Mapping[str, Any],
    after_state: Mapping[str, Any],
    before_camera: Mapping[str, Any],
    after_camera: Mapping[str, Any],
    focus_before: Sequence[Sequence[float]],
    focus_after: Sequence[Sequence[float]],
) -> VisualChange:
    """Difference a fixed camera's two images and depths around the given body-frame points.

    `focus_before` and `focus_after` are end-effector (and target) positions in the two snapshots; the checked
    area is the box around where they project, so moving arm links far from the hand do not drown out the object
    at it. The body's own grippers are masked out in both frames. A camera with no depth still gets the RGB check.
    """
    with Image.open(before_camera["image"]) as opened:
        before_rgb = np.asarray(opened.convert("RGB"), dtype=np.int16)
    with Image.open(after_camera["image"]) as opened:
        after_rgb = np.asarray(opened.convert("RGB"), dtype=np.int16)
    if before_rgb.shape != after_rgb.shape:
        raise ValueError(
            f"camera {camera!r} images differ in size: {before_rgb.shape[1]}x{before_rgb.shape[0]} before, "
            f"{after_rgb.shape[1]}x{after_rgb.shape[0]} after"
        )
    height, width = before_rgb.shape[:2]
    color_delta = np.max(np.abs(after_rgb - before_rgb), axis=2)
    own_before = _own_gripper_mask(body, before_state, before_camera, height, width)
    own_after = _own_gripper_mask(body, after_state, after_camera, height, width)
    before_depth = _load_depth(before_camera)
    after_depth = _load_depth(after_camera)
    before_valid = after_valid = None
    if before_depth is not None and after_depth is not None:
        before_valid = np.isfinite(before_depth) & (before_depth > 0)
        after_valid = np.isfinite(after_depth) & (after_depth > 0)
        depth_changed = (before_valid != after_valid) | (
            before_valid & after_valid & (np.abs(after_depth - before_depth) > _DEPTH_DELTA)
        )
        changed = depth_changed | (color_delta > _STRONG_COLOR_DELTA)
    else:
        changed = color_delta > _COLOR_DELTA
    changed &= ~own_before & ~own_after
    roi = _focus_roi(before_camera, after_camera, focus_before, focus_after, width, height)
    if roi is not None:
        inside = np.zeros((height, width), dtype=bool)
        left, top, right, bottom = roi
        inside[top:bottom + 1, left:right + 1] = True
        changed &= inside
    cleaned = cv2.morphologyEx(changed.astype(np.uint8), cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    cleaned = cv2.morphologyEx(cleaned, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    count, labels, stats, _ = cv2.connectedComponentsWithStats(cleaned, connectivity=8)
    regions: list[ChangeRegion] = []
    keep = np.zeros_like(changed)
    for index in range(1, count):
        left, top, box_width, box_height, area = (int(value) for value in stats[index])
        if area < _MIN_REGION_PIXELS:
            continue
        keep |= labels == index
        regions.append(ChangeRegion(area, left, top, left + box_width - 1, top + box_height - 1))
    regions.sort(key=lambda region: region.area, reverse=True)
    total = int(keep.sum())
    median_depth = median_abs_depth = p10 = p90 = None
    both_depths = (
        before_depth is not None and after_depth is not None
        and before_valid is not None and after_valid is not None
    )
    if total and both_depths:
        both = keep & before_valid & after_valid
        if both.any():
            signed_cm = (after_depth[both] - before_depth[both]) * 100.0
            median_depth = float(np.median(signed_cm))
            median_abs_depth = float(np.median(np.abs(signed_cm)))
            p10, p90 = (float(value) for value in np.percentile(np.abs(signed_cm), [10, 90]))
    return VisualChange(
        camera=camera,
        changed_pixels=total,
        fraction=total / float(height * width),
        regions=tuple(regions[:_MAX_REGIONS]),
        median_depth_change_cm=median_depth,
        median_abs_depth_change_cm=median_abs_depth,
        depth_p10_cm=p10,
        depth_p90_cm=p90,
        mask=keep if total else None,
    )


def _target_pose(action: Mapping[str, Any] | None) -> tuple[float, ...] | None:
    parameters = None if action is None else action.get("parameters")
    pose = None if not isinstance(parameters, Mapping) else parameters.get("pose")
    if isinstance(pose, Sequence) and not isinstance(pose, (str, bytes)) and len(pose) == 7:
        if all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in pose):
            return tuple(float(value) for value in pose)
    return None


def _commanded_opening(action: Mapping[str, Any] | None) -> float | None:
    if action is None:
        return None
    parameters = action.get("parameters")
    parameters = parameters if isinstance(parameters, Mapping) else {}
    kind = action.get("action_type")
    if kind in ("set_gripper", "move_ee", "move_joints"):
        value = parameters.get("gripper")
    elif kind == "go_home" and parameters.get("open_gripper", True):
        value = 1.0
    else:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _empty_reading(description: str) -> float | None:
    found = _EMPTY_CLOSE_READING.search(description)
    return float(found.group(1)) if found else None


def _gripper_review(
    before: float, after: float, action: Mapping[str, Any] | None, description: str
) -> GripperReview | None:
    command = _commanded_opening(action)
    if command is None and abs(after - before) <= _GRIPPER_MOVE:
        return None
    empty = _empty_reading(description)
    closing = command is not None and before - command > _GRIPPER_MOVE
    holding = None
    if closing and empty is not None and command <= empty + _GRASP_COMMAND_MARGIN:
        holding = after > empty + _EMPTY_CLOSE_MARGIN
    return GripperReview(before, after, command, empty, closing, holding)


def _load_depth(camera: Mapping[str, Any]) -> np.ndarray | None:
    path = camera.get("depth")
    if path is None:
        return None
    with np.load(Path(path)) as archive:
        return np.asarray(archive["depth"], dtype=float)


def _own_gripper_mask(
    body: Mapping[str, Any], state: Mapping[str, Any], camera: Mapping[str, Any], height: int, width: int
) -> np.ndarray:
    grippers = body.get("grippers") or {}
    if not any(grippers.values()):
        return np.zeros((height, width), dtype=bool)
    intrinsics = np.asarray(camera["intrinsics"], dtype=float)
    to_camera = np.linalg.inv(np.asarray(camera["extrinsics"], dtype=float))
    mask = np.zeros((height, width), dtype=np.uint8)
    for arm, arm_state in state["arms"].items():
        parts = grippers.get(arm)
        if not parts:
            continue
        at = to_camera @ pose_matrix(arm_state["ee_pose"])
        shown, _, _ = Gripper(parts, float(arm_state["gripper"])).raster(height, width, intrinsics, at)
        mask |= (shown >= 0).astype(np.uint8)
    size = 2 * _GRIPPER_MASK_GROW + 1
    return cv2.dilate(mask, np.ones((size, size), np.uint8)).astype(bool)


def _focus_roi(
    before_camera: Mapping[str, Any],
    after_camera: Mapping[str, Any],
    focus_before: Sequence[Sequence[float]],
    focus_after: Sequence[Sequence[float]],
    width: int,
    height: int,
) -> tuple[int, int, int, int] | None:
    xs: list[float] = []
    ys: list[float] = []
    for point in focus_before:
        px = project_point(point, before_camera)
        if px is not None:
            xs.append(px[0])
            ys.append(px[1])
    for point in focus_after:
        px = project_point(point, after_camera)
        if px is not None:
            xs.append(px[0]); ys.append(px[1])
    if not xs:
        return None
    left = max(0, int(math.floor(min(xs) - _FOCUS_MARGIN)))
    top = max(0, int(math.floor(min(ys) - _FOCUS_MARGIN)))
    right = min(width - 1, int(math.ceil(max(xs) + _FOCUS_MARGIN)))
    bottom = min(height - 1, int(math.ceil(max(ys) + _FOCUS_MARGIN)))
    if right < left or bottom < top:
        return None
    return left, top, right, bottom
