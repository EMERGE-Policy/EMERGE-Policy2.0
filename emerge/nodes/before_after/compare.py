"""Measurements from two immutable snapshots of one body; no action is sent and neither snapshot is changed.

Poses and optical camera extrinsics are in the body's frame, in metres. Motion is reported in centimetres
and degrees; ego axes are those of the gripper before it moved. Departed and appeared regions are evidence
of scene change, not object identities. Their pixel coordinates belong to their respective original images.
"""

from __future__ import annotations

import functools
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import cv2
import numpy as np
import trimesh
from PIL import Image, ImageDraw, ImageFont

from emerge.tools_library import rounded
from emerge.tools_library.images import (
    BACKGROUND,
    FONT_SIZE,
    GAP,
    LINE_WIDTH,
    PADDING,
    POINT_RADIUS,
    Annotation,
    _annotate,
)
from robot import RobotError
from robot.base.protocol.frames import matrix_pose, pose_matrix

if TYPE_CHECKING:
    from robot import RobotClient

_Vector = tuple[float, float, float]
_Pixel = tuple[float, float]
_Box = tuple[int, int, int, int]
_Grasp = Literal["unknown", "contact", "holding", "empty", "possible_drop", "opened", "unchanged"]

# Gripper calibration is optional and comes from the arm description, not the body name.
_EMPTY = re.compile(r"closed on nothing it reads about (\d+(?:\.\d+)?)")
_WIDTH = re.compile(r"(\d+(?:\.\d+)?)\s*[*\u00d7]\s*reading\s*-\s*(\d+(?:\.\d+)?)\s*\)?\s*cm")
# Signed local axis for each translation or rotation about the grasp point.
_AXES = {
    "ego_move_forward": (0, 1), "ego_move_backward": (0, -1), "ego_move_left": (1, 1),
    "ego_move_right": (1, -1), "ego_move_up": (2, 1), "ego_move_down": (2, -1),
    "ego_turn_left": (2, 1), "ego_turn_right": (2, -1), "ego_tilt_up": (1, -1),
    "ego_tilt_down": (1, 1), "ego_twist_left": (0, -1), "ego_twist_right": (0, 1),
}
# Depth noise floor in metres; smaller connected regions are not localized.
_DEPTH_CHANGE = 0.015
_MIN_AREA = 25
# Pixel margin around the body's own rasterized gripper meshes, and near-plane clip in metres.
_OWN_DILATE = 3
_NEAREST = 0.02
_ARM_COLORS = ("cyan", "deepskyblue", "springgreen", "violet")
_FONT = ImageFont.load_default(size=FONT_SIZE)
_LEGEND_FONT = ImageFont.load_default(size=13)


@dataclass(frozen=True, slots=True)
class ArmDiff:
    """An arm's measured motion and, when known, its commanded endpoint."""

    arm: str
    action_type: str | None
    action_status: str | None
    action_result: str | None
    ee_displacement_cm: float
    ee_delta_body_cm: _Vector
    ee_delta_ego_cm: _Vector
    ee_rotation_deg: float
    max_joint_delta_deg: float | None
    target_pose: tuple[float, ...] | None
    target_pos_error_cm: float | None
    target_rot_error_deg: float | None
    target_joint_error_deg: float | None
    target_reached: bool | None
    gripper_before: float
    gripper_after: float
    gripper_delta: float
    target_gripper: float | None
    grasp_indication: _Grasp
    estimated_width_cm: float | None
    empty_reading: float
    follow_error_cm: float | None = None


@dataclass(frozen=True, slots=True)
class ObjectChange:
    """Motion of a visible surface in the body's frame. No metric estimate is returned for an ambiguous match."""

    camera: str
    camera_moved: bool
    changed_ratio: float
    bbox_before: _Box | None
    bbox_after: _Box | None
    centroid_before_px: _Pixel | None
    centroid_after_px: _Pixel | None
    displacement_cm: float | None
    delta_body_cm: _Vector | None
    depth_change_p95_cm: float | None
    moved: bool
    method: Literal["difference", "foreground", "unavailable"] = "difference"
    evaluated: bool = True
    origin_body_cm: _Vector | None = None


@dataclass(frozen=True, slots=True)
class Comparison:
    """The measurements at full precision, with text, rounded message data and the annotated image for a peer."""

    body: str
    before_tick: int
    after_tick: int
    camera: str
    before_image: str
    after_image: str
    arms: tuple[ArmDiff, ...]
    object_change: ObjectChange
    text: str
    data: dict[str, Any]
    image: Image.Image


def _angle(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.degrees(np.arccos(np.clip((np.trace(a[:3, :3].T @ b[:3, :3]) - 1) / 2, -1, 1))))


def _arm_diff(
    arm: str, words: str, before: Mapping[str, Any], after: Mapping[str, Any], action: Mapping[str, Any],
) -> ArmDiff:
    a, b = pose_matrix(before["ee_pose"]), pose_matrix(after["ee_pose"])
    delta = 100 * (b[:3, 3] - a[:3, 3])
    distance = float(np.linalg.norm(delta))
    joints = np.asarray(after["joint_positions"])
    joint_delta = float(np.degrees(np.max(np.abs(joints - before["joint_positions"])))) if joints.size else None
    kind, status, params = action.get("action_type"), action.get("status"), action.get("parameters", {})
    # A rejected action may contain a string or an invalid pose. Never interpret it as a target.
    if status == "failed":
        params = {}
    target = None
    target_joints = None
    gripper = params.get("gripper")
    if kind == "move_ee" and len(params.get("pose", ())) == 7 and np.linalg.norm(params["pose"][3:]) > 0:
        target = pose_matrix(params["pose"])
    elif kind in _AXES:
        axis, sign = _AXES[kind]
        local = np.eye(4)
        if kind.startswith("ego_move_") and "cm" in params:
            local[axis, 3] = sign * params["cm"] / 100
            target = a @ local
        elif not kind.startswith("ego_move_") and "degrees" in params:
            local[:3, :3] = cv2.Rodrigues(np.eye(3)[axis] * sign * np.radians(params["degrees"]))[0]
            target = a @ local
    elif kind == "move_joints":
        target_joints = params.get("joints")
    elif kind == "go_home" and status != "failed":
        target_joints = np.zeros_like(joints)
        gripper = 1.0 if params.get("open_gripper", True) else None

    pos_error = rot_error = joint_error = reached = None
    g0, g1 = before["gripper"], after["gripper"]
    empty = _EMPTY.search(words)
    baseline = float(empty[1]) if empty else 0.05
    if target is not None:
        pos_error = float(100 * np.linalg.norm(b[:3, 3] - target[:3, 3]))
        rot_error = _angle(b, target)
        reached = pos_error <= 1.5 and rot_error <= 5
    elif target_joints is not None and joints.size and len(target_joints) == joints.size:
        offset = joints - target_joints
        if kind == "go_home":
            offset = (offset + np.pi) % (2 * np.pi) - np.pi
        joint_error = float(np.degrees(np.max(np.abs(offset))))
        reached = joint_error <= 5 and (gripper is None or abs(g1 - gripper) <= 0.08)
    elif kind == "set_gripper" and gripper is not None:
        reached = abs(g1 - max(gripper, baseline)) <= 0.08
    width = _WIDTH.search(words)
    dg = g1 - g0
    indication: _Grasp = "unchanged"
    if status == "failed":
        indication = "unknown"
    elif gripper is not None and gripper <= 0.35:
        if g1 <= baseline + 0.04:
            indication = "empty"
        elif dg < -0.04 and g1 > gripper + 0.04:
            indication = "contact"
            if kind == "set_gripper":
                reached = None
        else:
            indication = "unknown"
    elif gripper is not None and gripper > 0.75:
        indication = "opened" if g1 > 0.75 and abs(g1 - gripper) <= 0.08 else "unknown"
    elif gripper is not None:
        indication = "unknown"
    return ArmDiff(
        arm, kind, status, action.get("result"), distance, tuple(delta.tolist()), tuple((a[:3, :3].T @ delta).tolist()),
        _angle(a, b), joint_delta, tuple(matrix_pose(target)) if target is not None else None, pos_error, rot_error,
        joint_error, False if status == "failed" else reached, g0, g1, dg, gripper, indication,
        max(0.0, float(width[1]) * g1 - float(width[2])) if width else None, baseline,
    )


def assess_grasp(
    arm: ArmDiff, change: ObjectChange, previous: str | None = None, *,
    poses: tuple[Sequence[float], Sequence[float]] | None = None,
) -> ArmDiff:
    """Grasp evidence for one interval. A close alone establishes at most contact.

    A tracked surface should move as if attached to the fingers. For rotations, transform its
    observed start position through the two end-effector frames. All residuals are in cm.
    """
    if arm.action_status == "failed" or arm.target_gripper is not None:
        return arm
    g0, g1 = arm.gripper_before, arm.gripper_after
    closed = arm.empty_reading + 0.04
    if g1 <= closed:
        if previous == "holding" and g0 > closed and arm.gripper_delta < -0.05:
            return replace(arm, grasp_indication="possible_drop")
        if previous is None and g0 > closed and arm.gripper_delta < -0.05:
            return replace(arm, grasp_indication="unknown")
        if previous in ("empty", "contact") or arm.ee_displacement_cm >= 1 or g0 > closed:
            return replace(arm, grasp_indication="empty")
        return arm
    if g1 > 0.85:
        return arm
    if (arm.ee_displacement_cm < 1 and arm.ee_rotation_deg < 5
            and (change.displacement_cm is None or change.displacement_cm < 1)):
        if change.evaluated and abs(arm.gripper_delta) <= 0.04 and previous in ("contact", "holding"):
            return replace(arm, grasp_indication=previous)
        return arm
    if (not change.evaluated or change.delta_body_cm is None or abs(arm.gripper_delta) > 0.04
            or g0 <= closed or previous in ("opened", "empty", "possible_drop")):
        return replace(arm, grasp_indication="unknown")
    expected = np.asarray(arm.ee_delta_body_cm)
    if poses is not None and change.origin_body_cm is not None:
        a, b = (pose_matrix(pose) for pose in poses)
        offset = np.asarray(change.origin_body_cm) - 100 * a[:3, 3]
        if np.linalg.norm(offset) > 12:
            return replace(arm, grasp_indication="unknown")
        expected = expected + (b[:3, :3] @ a[:3, :3].T - np.eye(3)) @ offset
    elif arm.ee_rotation_deg > 5:
        return replace(arm, grasp_indication="unknown")
    error = float(np.linalg.norm(expected - change.delta_body_cm))
    distance = float(np.linalg.norm(expected))
    follows = (distance >= 1 and error <= max(1.5, 0.25 * distance)
               and np.dot(expected, change.delta_body_cm) >= 0.5 * distance ** 2)
    # An object can fall while the fingers jam. In the tabletop frame +z points up.
    indication: _Grasp = "holding" if follows else "unknown"
    if (previous == "holding" and not follows and change.delta_body_cm[2] < -3
            and change.delta_body_cm[2] - expected[2] < -3):
        indication = "possible_drop"
    return replace(arm, grasp_indication=indication, follow_error_cm=error)


@dataclass(frozen=True, slots=True)
class _View:
    """A snapshot in optical coordinates; `to_body` takes points in metres to the body's frame."""

    rgb: np.ndarray
    depth: np.ndarray | None
    k: np.ndarray
    to_body: np.ndarray

    @classmethod
    def load(cls, entry: Mapping[str, Any]) -> _View:
        try:
            with Image.open(entry["image"]) as image:
                rgb = np.asarray(image.convert("RGB"))
            depth = None
            if entry["depth"] is not None:
                with np.load(entry["depth"]) as archive:
                    depth = archive["depth"]
        except FileNotFoundError as e:
            raise RobotError(f"missing snapshot file {e.filename!r}; select an available snapshot") from e
        return cls(rgb, depth, np.asarray(entry["intrinsics"]), np.asarray(entry["extrinsics"]))

    def project(self, point: Sequence[float]) -> _Pixel | None:
        optical = np.linalg.solve(self.to_body, [*point, 1.0])[:3]
        if optical[2] <= 0:
            return None
        x, y = (self.k @ optical)[:2] / optical[2]
        return (float(x), float(y)) if 0 <= x < self.rgb.shape[1] and 0 <= y < self.rgb.shape[0] else None

    def points(self, rows: np.ndarray, cols: np.ndarray) -> np.ndarray:
        """Measured points in body coordinates, one per input pixel."""
        assert self.depth is not None
        rays = np.column_stack((cols, rows, np.ones(len(cols)))) @ np.linalg.inv(self.k).T
        return (rays * self.depth[rows, cols, None]) @ self.to_body[:3, :3].T + self.to_body[:3, 3]


@functools.lru_cache(maxsize=32)
def _load_mesh(path: str, mtime_ns: int) -> tuple[np.ndarray, np.ndarray]:
    """Cached triangle vertices and face indices of a gripper part mesh, keyed by path and modification time."""
    mesh = trimesh.load(path, force="mesh")
    return np.asarray(mesh.vertices, dtype=float), np.asarray(mesh.faces, dtype=np.int32)


def _gripper_mask(
    grippers: Mapping[str, Sequence[Mapping[str, Any]]],
    arms: Mapping[str, Mapping[str, Any]],
    view: _View,
) -> np.ndarray:
    """Pixels of `view` covered by the body's own grippers at `arms`, dilated by `_OWN_DILATE` pixels."""
    height, width = view.rgb.shape[:2]
    mask = np.zeros((height, width), dtype=np.uint8)
    to_camera = np.linalg.inv(view.to_body)
    fx, fy, cx, cy = view.k[0, 0], view.k[1, 1], view.k[0, 2], view.k[1, 2]
    for arm, parts in grippers.items():
        if not parts or arm not in arms:
            continue
        ee_in_cam = to_camera @ pose_matrix(arms[arm]["ee_pose"])
        opening = float(arms[arm]["gripper"])
        for part in parts:
            mesh_path = str(part["mesh"])
            vertices, faces = _load_mesh(mesh_path, os.stat(mesh_path).st_mtime_ns)
            placed = pose_matrix(part["pose"])
            placed[:3, 3] += np.asarray(part["opening"], dtype=float) * opening
            in_cam = ee_in_cam @ placed
            corners = (vertices @ in_cam[:3, :3].T + in_cam[:3, 3])[faces]
            corners = corners[(corners[:, :, 2] > _NEAREST).all(1)]
            if not len(corners):
                continue
            pixels = corners[:, :, :2] / corners[:, :, 2:] * np.array([fx, fy]) + np.array([cx, cy])
            for triangle in np.round(pixels * 16).astype(np.int32):
                cv2.fillConvexPoly(mask, triangle, 1, cv2.LINE_8, shift=4)
    if mask.any():
        kernel = np.ones((2 * _OWN_DILATE + 1,) * 2, dtype=np.uint8)
        mask = cv2.dilate(mask, kernel)
    return mask.astype(bool)


def _warp(before: _View, after: _View, ignore: np.ndarray | None = None) -> tuple[np.ndarray, np.ndarray]:
    """Nearest visible before pixel at each after pixel (-1 for holes), and its depth in the after camera."""
    assert before.depth is not None
    keep = np.isfinite(before.depth) & (before.depth > 0)
    if ignore is not None:
        keep &= ~ignore
    rows, cols = np.nonzero(keep)
    height, width = after.rgb.shape[:2]
    source = np.full((height, width), -1, dtype=int)
    depth = np.full((height, width), np.nan)
    if not len(rows):
        return source, depth
    optical = (before.points(rows, cols) - after.to_body[:3, 3]) @ after.to_body[:3, :3]
    front = optical[:, 2] > 0
    optical = optical[front]
    if not len(optical):
        return source, depth
    xy = np.rint((optical @ after.k.T)[:, :2] / optical[:, 2:]).astype(int)
    inside = (xy[:, 0] >= 0) & (xy[:, 0] < width) & (xy[:, 1] >= 0) & (xy[:, 1] < height)
    dest = xy[inside, 1] * width + xy[inside, 0]
    z = optical[inside, 2]
    # Sort each destination by depth: the frontmost surface wins even at collisions.
    order = np.lexsort((z, dest))
    pixels, first = np.unique(dest[order], return_index=True)
    winners = order[first]
    source.flat[pixels] = (rows * before.rgb.shape[1] + cols)[front][inside][winners]
    depth.flat[pixels] = z[winners]
    return source, depth


def _component(mask: np.ndarray, own: list[_Pixel]) -> np.ndarray:
    """Prefer a region not confined to a moving fingertip; keep the fingertip region when it is all we see."""
    _, labels, stats, centers = cv2.connectedComponentsWithStats(mask.astype(np.uint8))
    candidates = np.flatnonzero(stats[1:, cv2.CC_STAT_AREA] >= _MIN_AREA) + 1
    if not len(candidates):
        return np.zeros_like(mask)
    apart = [i for i in candidates if all(np.linalg.norm(centers[i] - p) > 2 * POINT_RADIUS for p in own)]
    kept = np.asarray(apart) if apart else candidates
    return labels == kept[np.argmax(stats[kept, cv2.CC_STAT_AREA])]


def _region(view: _View, mask: np.ndarray) -> tuple[_Box | None, _Pixel | None, np.ndarray | None]:
    rows, cols = np.nonzero(mask)
    if not len(rows):
        return None, None, None
    box = (int(cols.min()), int(rows.min()), int(cols.max()), int(rows.max()))
    point = None
    if view.depth is not None:
        d = view.depth[rows, cols]
        ok = np.isfinite(d) & (d > 0)
        if ok.any():
            point = view.points(rows[ok], cols[ok]).mean(0)
    return box, (float(cols.mean()), float(rows.mean())), point


def _overlap_core(
    departed: np.ndarray, appeared: np.ndarray, valid: np.ndarray, before_depth: np.ndarray, after_depth: np.ndarray,
) -> np.ndarray:
    """Unchanged foreground interior shared by an object whose before and after silhouettes overlap.

    When an object moves less than its own width, `departed = B \\ A` and `appeared = A \\ B` are only its trailing
    and leading crescents. Adding `overlap = B ∩ A` (elevated foreground components adjacent to both crescents)
    reconstructs `B = departed | overlap` and `A = appeared | overlap` so centroid displacement is unbiased.
    """
    revealed = departed & valid
    if not revealed.any() or not appeared.any():
        return np.zeros_like(departed)
    bg_depth = float(np.median(after_depth[revealed]))
    foreground = (
        valid & ~departed & ~appeared
        & (before_depth < bg_depth - _DEPTH_CHANGE) & (after_depth < bg_depth - _DEPTH_CHANGE)
    )
    if not foreground.any():
        return np.zeros_like(departed)
    kernel = np.ones((5, 5), dtype=np.uint8)
    near_departed = cv2.dilate(departed.astype(np.uint8), kernel).astype(bool)
    near_appeared = cv2.dilate(appeared.astype(np.uint8), kernel).astype(bool)
    count, labels = cv2.connectedComponents(foreground.astype(np.uint8), connectivity=8)
    overlap = np.zeros_like(departed)
    for index in range(1, count):
        piece = labels == index
        if (piece & near_departed).any() and (piece & near_appeared).any():
            overlap |= piece
    return overlap


def _foreground(
    depth: np.ndarray, valid: np.ndarray, changed: np.ndarray, background: float,
) -> np.ndarray | None:
    """One elevated component touching the changed pixels. Two moving objects need a tighter focus."""
    raised = valid & (depth < background - _DEPTH_CHANGE)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(raised.astype(np.uint8))
    support = np.bincount(labels[changed], minlength=count)
    candidates = np.flatnonzero((stats[1:, cv2.CC_STAT_AREA] >= _MIN_AREA) & (support[1:] >= 6)) + 1
    if len(candidates) != 1:
        return None
    return labels == candidates[0]


def _scene(
    camera: str, before: _View, after: _View, target: Sequence[float] | None, own: list[_Pixel],
    own_before: np.ndarray, own_after: np.ndarray, *, recover: bool = True,
) -> tuple[ObjectChange, np.ndarray, np.ndarray]:
    """Compare aligned views. With `recover=False` only departed/appeared surfaces are used for the baseline."""
    moved = bool(np.max(np.abs(after.to_body - before.to_body)) > 1e-4)
    shape = after.rgb.shape[:2]
    evaluated = np.ones(shape, dtype=bool)
    depth = before.depth
    rgb = cv2.GaussianBlur(before.rgb, (5, 5), 0)
    source = None
    if moved:
        if depth is None:
            blank = np.zeros(shape, dtype=bool)
            return ObjectChange(camera, True, 0, None, None, None, None, None, None, None, False,
                                "unavailable", False), blank, blank
        source, depth = _warp(before, after, ignore=own_before)
        evaluated = (source >= 0) & ~own_after
        rgb = rgb.reshape(-1, 3)[np.maximum(source, 0)]
    else:
        evaluated &= ~(own_before | own_after)
    difference = cv2.absdiff(rgb, cv2.GaussianBlur(after.rgb, (5, 5), 0)).max(axis=2)
    signed = np.zeros(shape)
    valid = np.zeros(shape, dtype=bool)
    if depth is not None and after.depth is not None:
        valid = evaluated & np.isfinite(depth) & (depth > 0) & np.isfinite(after.depth) & (after.depth > 0)
        np.subtract(after.depth, depth, out=signed, where=valid)
    if target is not None:
        # Include the surface at either tick: a departed object can expose distant background.
        focus = after.project(target)
        rows, cols = np.indices(shape)
        roi = np.zeros(shape, dtype=bool)
        if focus is not None:
            roi = (np.abs(cols - focus[0]) <= 100) & (np.abs(rows - focus[1]) <= 100)
        if valid.any():
            r, c = np.nonzero(valid)
            br, bc = (r, c) if source is None else np.unravel_index(source[r, c], before.rgb.shape[:2])
            roi[r, c] = ((np.linalg.norm(before.points(br, bc) - target, axis=1) <= 0.25)
                         | (np.linalg.norm(after.points(r, c) - target, axis=1) <= 0.25))
        evaluated &= roi
    mask = evaluated & ((difference > 25) | (np.abs(signed) > _DEPTH_CHANGE))
    mask = cv2.morphologyEx(mask.astype(np.uint8), cv2.MORPH_OPEN, np.ones((3, 3), np.uint8)).astype(bool)
    departed = _component(mask & (signed > _DEPTH_CHANGE), own)
    appeared = _component(mask & (signed < -_DEPTH_CHANGE), own)
    if not appeared.any() and not departed.any():
        appeared = _component(mask, own)
    full_before_on_after = departed
    full_after = appeared
    if depth is not None and after.depth is not None and departed.any() and appeared.any():
        overlap = _overlap_core(departed, appeared, valid & evaluated, depth, after.depth)
        if overlap.any():
            full_before_on_after = departed | overlap
            full_after = appeared | overlap
    paired = True
    recovered = False
    changed = mask & (np.abs(signed) > _DEPTH_CHANGE)
    if recover and depth is not None and after.depth is not None and changed.any():
        # A lift towards a top-down camera can have only one sign of depth change. Find the whole
        # elevated surface at each tick, including its shared footprint, on a dominant flat tabletop.
        q25, table, q75 = np.percentile(depth[valid], (25, 50, 75))
        if q75 - q25 < _DEPTH_CHANGE:
            # A finger may hide the trailing edge of a small shift. Include the pixel just inside the contour.
            adjacent = cv2.dilate(changed.astype(np.uint8), np.ones((3, 3), np.uint8)).astype(bool)
            first = _foreground(depth, valid & evaluated, adjacent, table)
            second = _foreground(after.depth, valid & evaluated, adjacent, table)
            paired = first is not None and second is not None
            if first is not None and second is not None:
                d0, d1 = np.median(depth[first]), np.median(after.depth[second])
                # Correct projected area for distance. Reject heavy clipping, replacements and occluders.
                area_ratio = (first.sum() * d0**2) / (second.sum() * d1**2)
                color_gap = np.linalg.norm(np.median(rgb[first], axis=0) - np.median(after.rgb[second], axis=0))
                paired = 0.25 <= area_ratio <= 4 and color_gap < 80
                if paired and (not departed.any() or not appeared.any() or abs(d0 - d1) > _DEPTH_CHANGE):
                    full_before_on_after, full_after = first, second
                    recovered = True
    original = full_before_on_after
    if source is not None:
        original = np.zeros(before.rgb.shape[:2], dtype=bool)
        original.flat[source[full_before_on_after]] = True
    box0, center0, p0 = _region(before, original)
    box1, center1, p1 = _region(after, full_after)
    delta = 100 * (p1 - p0) if paired and p0 is not None and p1 is not None else None
    ratio = float(mask.sum() / max(1, evaluated.sum()))
    depths = np.abs(signed[mask & valid])
    change = ObjectChange(
        camera, moved, ratio, box0, box1, center0, center1, float(np.linalg.norm(delta)) if delta is not None else None,
        tuple(delta.tolist()) if delta is not None else None, float(np.percentile(depths, 95) * 100) if depths.size
        else None, ratio >= 0.002 or box0 is not None or box1 is not None,
        "unavailable" if delta is None else "foreground" if recovered else "difference", bool(evaluated.any()),
        tuple((100 * p0).tolist()) if delta is not None and p0 is not None else None,
    )
    return change, departed, appeared


def _mark(
    pen: ImageDraw.ImageDraw, kind: Literal["point", "arrow", "text"], color: str, points: list[_Pixel], text: str = "",
) -> None:
    annotation = Annotation(kind=kind, points=[list(p) for p in points], color=color,
                            text=text.encode("ascii", "replace").decode() or None)
    _annotate(pen, annotation, points)


def _draw(
    before: _View, after: _View, ticks: tuple[int, int], arms: tuple[ArmDiff, ...],
    states: tuple[Mapping[str, Any], Mapping[str, Any]], change: ObjectChange, departed: np.ndarray,
    appeared: np.ndarray, target: Sequence[float] | None, footer: list[str],
) -> Image.Image:
    tinted = after.rgb.copy()
    for mask, color in ((departed, [255, 225, 30]), (appeared, [255, 92, 28])):
        tinted[mask] = 0.7 * tinted[mask] + 0.3 * np.asarray(color)
    left, right = Image.fromarray(before.rgb), Image.fromarray(tinted)
    pen0, pen1 = ImageDraw.Draw(left), ImageDraw.Draw(right)
    if change.bbox_before is not None:
        pen0.rectangle(change.bbox_before, outline="yellow", width=LINE_WIDTH)
    if change.bbox_after is not None:
        pen1.rectangle(change.bbox_after, outline="orange", width=LINE_WIDTH)
    placed_labels: list[tuple[float, float, float, float]] = []
    if (not change.camera_moved and change.displacement_cm is not None
            and change.centroid_before_px is not None and change.centroid_after_px is not None):
        _mark(pen1, "arrow", "orange", [change.centroid_before_px, change.centroid_after_px])
        label = f"obj {change.displacement_cm:.1f}cm"
        label_w = _FONT.getlength(label)
        box = change.bbox_after
        lx = box[0] if box is not None else change.centroid_after_px[0]
        if box is not None:
            ly = box[1] - FONT_SIZE - PADDING if box[1] >= FONT_SIZE + PADDING else box[3] + PADDING
        else:
            ly = change.centroid_after_px[1] - FONT_SIZE - PADDING
        ox = max(PADDING, min(lx, right.width - int(label_w) - PADDING))
        oy = max(PADDING, min(ly, right.height - FONT_SIZE - PADDING))
        _mark(pen1, "text", "orange", [(ox, oy)], label)
        placed_labels.append((ox, oy, ox + label_w, oy + FONT_SIZE + 4))
    for index, arm in enumerate(arms):
        color = _ARM_COLORS[index % len(_ARM_COLORS)]
        p0, p1 = (state[arm.arm]["ee_pose"][:3] for state in states)
        xy0, start, end = before.project(p0), after.project(p0), after.project(p1)
        if xy0 is not None:
            _mark(pen0, "point", color, [xy0])
        if end is not None:
            label = f"{arm.arm} {arm.ee_displacement_cm:.1f}cm"
            label_w = _FONT.getlength(label)
            if start is None or start == end:
                _mark(pen1, "point", color, [end])
            else:
                _mark(pen1, "arrow", color, [start, end])
            ax = max(PADDING, min(end[0] + POINT_RADIUS, right.width - int(label_w) - PADDING))
            ay = min(end[1] + POINT_RADIUS + PADDING, right.height - FONT_SIZE - PADDING)
            # Try each row once, nearest first. At a crowded image edge the label may have to overlap.
            ay = max(PADDING, ay)
            rows = range(PADDING, right.height - FONT_SIZE + 1, FONT_SIZE + 2 * PADDING)
            for candidate in [ay, *sorted(rows, key=lambda y: abs(y - ay))]:
                if all(ax + label_w < x0 or ax > x1 or candidate + FONT_SIZE + 4 <= y0 or candidate >= y1
                       for x0, y0, x1, y1 in placed_labels):
                    ay = candidate
                    break
            _mark(pen1, "text", color, [(ax, ay)], label)
            placed_labels.append((ax, ay, ax + label_w, ay + FONT_SIZE + 4))
        if arm.target_pose is not None and (xy := after.project(arm.target_pose[:3])) is not None:
            x, y = xy
            r = POINT_RADIUS
            pen1.ellipse((x - r, y - r, x + r, y + r), outline="lime", width=LINE_WIDTH)
    if target is not None and (xy := before.project(target)) is not None:
        x, y = xy
        pen0.line((x - POINT_RADIUS, y, x + POINT_RADIUS, y), fill="magenta", width=LINE_WIDTH)
        pen0.line((x, y - POINT_RADIUS, x, y + POINT_RADIUS), fill="magenta", width=LINE_WIDTH)
    footer = [line.encode("ascii", "replace").decode() for line in footer]
    band = FONT_SIZE + 2 * PADDING
    width = max(left.width + GAP + right.width, int(max(map(_FONT.getlength, footer))) + 2 * PADDING)
    height = max(left.height, right.height)
    canvas = Image.new("RGB", (width, height + band * (1 + len(footer))), BACKGROUND)
    pen = ImageDraw.Draw(canvas)
    for panel, title, offset in ((left, f"Before (tick {ticks[0]})", 0),
                                 (right, f"After (tick {ticks[1]})", left.width + GAP)):
        canvas.paste(panel, (offset, band))
        pen.text((offset + PADDING, PADDING), title, fill="white", font=_FONT)
    legend = [("yellow", "before"), ("orange", "after"), ("cyan", "EE"), ("lime", "target")]
    if target is not None:
        legend.append(("magenta", "focus"))
    cursor = width - PADDING
    title_end = left.width + GAP + PADDING + int(_FONT.getlength(f"After (tick {ticks[1]})")) + 12
    for color, label in reversed(legend):
        item_w = int(_LEGEND_FONT.getlength(label)) + 16
        if cursor - item_w < title_end:
            break
        cursor -= item_w
        pen.rectangle((cursor, PADDING + 4, cursor + 8, PADDING + 12), fill=color)
        pen.text((cursor + 12, PADDING + 1), label, fill="#d8d8d8", font=_LEGEND_FONT)
        cursor -= 8
    for i, line in enumerate(footer, start=1):
        pen.text((PADDING, height + band * i + PADDING), line, fill="white", font=_FONT)
    return canvas


def compare_ticks(
    robot: RobotClient, before_tick: int, after_tick: int, *, camera: str | None = None,
    actions: Mapping[str, Mapping[str, Any]] | None = None, target_point: Sequence[float] | None = None,
    previous: Mapping[str, str] | None = None, paired: bool | None = None,
) -> Comparison:
    """Compare two recorded ticks, optionally around a body-frame point in metres. Raises `RobotError` for a
    missing snapshot or camera. Without a camera, the first shared non-wrist view takes precedence."""
    if paired is False:
        actions = None
    record = robot.read_body()
    states, cameras = [], []
    for tick in (before_tick, after_tick):
        state, obs = robot.read_state(tick), robot.read_observation(tick)
        if state is None or obs is None:
            raise RobotError(f"no complete snapshot at tick {tick} of body {robot.body!r}; choose a recorded tick")
        states.append(state["arms"])
        cameras.append(obs["cameras"])
    shared = [name for name in cameras[0] if name in cameras[1]]
    if not shared or (camera is not None and camera not in shared):
        raise RobotError(f"camera {camera!r} unavailable at ticks {before_tick} and {after_tick}; shared: {shared}")
    if camera is None:
        camera = next((name for name in shared if "on the wrist of" not in record["cameras"][name]), shared[0])
    entries = [snapshot[camera] for snapshot in cameras]
    before, after = map(_View.load, entries)
    paths = [Path(entry["image"]).relative_to(robot.session_dir).as_posix() for entry in entries]
    arms = tuple(_arm_diff(name, record["arms"][name], states[0][name], state, (actions or {}).get(name, {}))
                 for name, state in states[1].items() if name in states[0])
    own = [xy for arm in arms if arm.ee_displacement_cm > 0.5 for state in states
           if (xy := after.project(state[arm.arm]["ee_pose"][:3])) is not None]
    grippers = record.get("grippers", {})
    own_before = _gripper_mask(grippers, states[0], before)
    own_after = _gripper_mask(grippers, states[1], after)
    change, departed, appeared = _scene(camera, before, after, target_point, own, own_before, own_after)
    arms = tuple(assess_grasp(arm, change, (previous or {}).get(arm.arm),
                              poses=(states[0][arm.arm]["ee_pose"], states[1][arm.arm]["ee_pose"])) for arm in arms)
    if paired is False:
        arms = tuple(replace(arm, grasp_indication="unknown", follow_error_cm=None) for arm in arms)
    motions, readings = [], []
    for arm in arms:
        motion = f"{arm.arm}: {arm.action_type or 'EE'} {arm.ee_displacement_cm:.1f}cm, {arm.ee_rotation_deg:.1f}deg"
        if arm.target_pos_error_cm is not None:
            motion += f"; error {arm.target_pos_error_cm:.1f}cm/{arm.target_rot_error_deg:.1f}deg"
        elif arm.target_joint_error_deg is not None:
            motion += f"; joint error {arm.target_joint_error_deg:.1f}deg"
        if arm.action_status == "failed":
            motion += " (failed)"
        motions.append(motion)
        status = (f"({arm.grasp_indication}, ~{arm.estimated_width_cm:.1f}cm)"
                  if arm.grasp_indication in ("holding", "contact") and arm.estimated_width_cm is not None
                  else f"({arm.grasp_indication})")
        if arm.follow_error_cm is not None:
            status += f", follow error {arm.follow_error_cm:.1f}cm"
        readings.append(f"{arm.arm}: gripper {arm.gripper_before:.2f} -> {arm.gripper_after:.2f} {status}")
    scene = f"{camera}: {change.changed_ratio:.1%} of evaluated pixels changed"
    if change.camera_moved:
        scene = (f"{scene} (camera motion compensated)" if before.depth is not None
                 else f"{camera}: camera moved without depth; scene change not evaluated")
    if not change.evaluated and not change.camera_moved:
        scene = f"{camera}: no visible region; scene change not evaluated"
    if change.displacement_cm is not None:
        scene += f"; estimated scene displacement {change.displacement_cm:.1f}cm"
    elif change.depth_change_p95_cm is not None:
        scene += f"; depth change p95 {change.depth_change_p95_cm:.1f}cm"
    footer = [line for line in (" | ".join(motions), " | ".join(readings), scene) if line]
    if paired is False:
        footer.append("Snapshots skipped or superseded: motion only, no action attribution.")
    image = _draw(before, after, (before_tick, after_tick), arms, (states[0], states[1]), change,
                  departed, appeared, target_point, footer)
    text = "\n".join([f"Ticks {before_tick} -> {after_tick}: {paths[0]} -> {paths[1]}", *footer])
    data = rounded({
        "body": robot.body,
        "action_paired": paired,
        "before_tick": before_tick,
        "after_tick": after_tick,
        "camera": camera,
        "before_image": paths[0],
        "after_image": paths[1],
        "target_point": target_point,
        "arms": [asdict(arm) for arm in arms],
        "object_change": asdict(change),
    })
    return Comparison(robot.body, before_tick, after_tick, camera, *paths, arms, change, text, data, image)
