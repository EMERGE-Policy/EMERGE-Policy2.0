"""Before-after comparison of two consecutive robot snapshots: state kinematics, gripper reading, and visual change.

Given the state, observation and action records of a body at `before_tick` and `after_tick`, `compare_ticks`
computes three objective signals without judging whether the higher-level task succeeded:

    arm motion    exact end-effector translation (cm) and rotation (deg) from state.json, plus command error when
                  the latest action specifies a target pose or ego displacement
    gripper       opening reading before and after, estimated finger gap, and whether a closing action stopped
                  above the empty-close baseline
    scene change  RGB and depth differences on a fixed camera, with the largest changed region's area ratio,
                  bounding box, and depth shift

It also renders a side-by-side annotated PNG (before and after frames, end-effector motion arrow, optional target
marker, changed-region box, and a concise footer) using the same drawing conventions as `tools_library/images.py`.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageColor, ImageDraw, ImageFont

from robot.base.protocol.actions import ActionFile
from robot.base.protocol.frames import pose_matrix

from emerge.tools_library import DECIMALS, rounded

# Gripper opening reading below which a closed parallel gripper (e.g. ARX X5, ~0.19 empty) is likely empty.
EMPTY_GRIPPER_THRESHOLD = 0.22
# Thresholds for reporting an arm as having reached a commanded target pose.
POSITION_TOLERANCE_CM = 1.0
ROTATION_TOLERANCE_DEG = 5.0
# Pixel-level thresholds for detecting scene/object change on a fixed camera.
_RGB_DIFF_THRESHOLD = 28.0
_DEPTH_DIFF_THRESHOLD_M = 0.015
_MIN_REGION_PIXELS = 80
# Minimum significant change ratio (fraction of image pixels) to highlight a scene-change box.
_MIN_CHANGE_RATIO = 0.001
# Radius around projected end-effector positions (pixels) masked out when isolating object change from arm motion.
_EE_MASK_RADIUS = 28
# Drawing style, matching `emerge/tools_library/images.py`.
_LINE_WIDTH = 3
_POINT_RADIUS = 6
_ARROW_HEAD = 16
_FONT_SIZE = 16
_PADDING = 6
_GAP = 8
_BACKGROUND = "#202020"
_FONT = ImageFont.load_default(size=_FONT_SIZE)


@dataclass(frozen=True, slots=True)
class ArmDiff:
    """Measured kinematic and gripper change of one arm between two ticks."""

    arm: str
    translation_cm: float
    rotation_deg: float
    delta_xyz_cm: tuple[float, float, float]
    before_gripper: float
    after_gripper: float
    gripper_delta: float
    gripper_note: str
    action_type: str | None
    action_status: str | None
    action_result: str | None
    target_error_cm: float | None
    target_error_deg: float | None
    reached_target: bool | None
    before_pose: tuple[float, ...]
    after_pose: tuple[float, ...]
    target_pose: tuple[float, ...] | None

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "arm": self.arm,
            "translation_cm": rounded(self.translation_cm),
            "rotation_deg": rounded(self.rotation_deg),
            "delta_xyz_cm": rounded(list(self.delta_xyz_cm)),
            "gripper": {
                "before": rounded(self.before_gripper),
                "after": rounded(self.after_gripper),
                "delta": rounded(self.gripper_delta),
                "note": self.gripper_note,
            },
        }
        if self.action_type is not None:
            payload["action"] = {
                "action_type": self.action_type,
                "status": self.action_status,
                "result": self.action_result,
            }
        if self.target_error_cm is not None:
            payload["target_error_cm"] = rounded(self.target_error_cm)
        if self.target_error_deg is not None:
            payload["target_error_deg"] = rounded(self.target_error_deg)
        if self.reached_target is not None:
            payload["reached_target"] = self.reached_target
        return payload


@dataclass(frozen=True, slots=True)
class SceneDiff:
    """Visual and depth change measured on one camera between two ticks."""

    camera: str
    is_wrist_camera: bool
    changed_ratio: float
    bbox: tuple[int, int, int, int] | None
    centroid_shift_px: tuple[float, float] | None
    mean_depth_change_cm: float | None
    max_depth_change_cm: float | None
    note: str

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "camera": self.camera,
            "is_wrist_camera": self.is_wrist_camera,
            "changed_ratio": round(self.changed_ratio, 4),
            "note": self.note,
        }
        if self.bbox is not None:
            payload["bbox"] = list(self.bbox)
        if self.centroid_shift_px is not None:
            payload["centroid_shift_px"] = rounded(list(self.centroid_shift_px))
        if self.mean_depth_change_cm is not None:
            payload["mean_depth_change_cm"] = rounded(self.mean_depth_change_cm)
        if self.max_depth_change_cm is not None:
            payload["max_depth_change_cm"] = rounded(self.max_depth_change_cm)
        return payload


@dataclass(frozen=True, slots=True)
class Comparison:
    """Complete result of comparing two consecutive snapshots of one body."""

    body: str
    before_tick: int
    after_tick: int
    arms: tuple[ArmDiff, ...]
    scene: SceneDiff | None
    text: str
    data: dict[str, Any]
    image: Image.Image | None


def compare_ticks(
    body: str,
    before_state: Mapping[str, Any],
    after_state: Mapping[str, Any],
    before_obs: Mapping[str, Any] | None,
    after_obs: Mapping[str, Any] | None,
    action_file: ActionFile,
    camera: str | None,
    *,
    is_wrist_camera: bool = False,
) -> Comparison:
    """Compare `before_state`/`before_obs` with `after_state`/`after_obs` for `body`.

    Returns exact per-arm end-effector displacement, command-target error when applicable, gripper reading analysis,
    camera-based scene change statistics, a concise human- and model-readable text summary, structured JSON data,
    and an annotated side-by-side comparison image when both snapshots carry the selected camera.
    """
    before_tick = int(before_state["tick"])
    after_tick = int(after_state["tick"])
    arm_diffs = tuple(
        _compare_arm(arm, before_state["arms"][arm], after_state["arms"][arm], action_file.arms.get(arm))
        for arm in after_state["arms"]
        if arm in before_state["arms"]
    )
    scene_diff: SceneDiff | None = None
    image: Image.Image | None = None
    if (
        camera is not None
        and before_obs is not None
        and after_obs is not None
        and camera in before_obs["cameras"]
        and camera in after_obs["cameras"]
    ):
        before_cam = before_obs["cameras"][camera]
        after_cam = after_obs["cameras"][camera]
        before_rgb = np.asarray(Image.open(before_cam["image"]).convert("RGB"))
        after_rgb = np.asarray(Image.open(after_cam["image"]).convert("RGB"))
        before_depth = _load_depth(before_cam.get("depth"))
        after_depth = _load_depth(after_cam.get("depth"))
        scene_diff = _compare_scene(
            camera,
            before_rgb,
            after_rgb,
            before_depth,
            after_depth,
            before_cam,
            after_cam,
            arm_diffs,
            is_wrist_camera=is_wrist_camera,
        )
        image = _render_comparison(
            body,
            camera,
            before_tick,
            after_tick,
            before_rgb,
            after_rgb,
            before_cam,
            after_cam,
            arm_diffs,
            scene_diff,
        )
    text = _format_summary(body, before_tick, after_tick, arm_diffs, scene_diff)
    data: dict[str, Any] = {
        "body": body,
        "before_tick": before_tick,
        "after_tick": after_tick,
        "arms": [diff.to_json() for diff in arm_diffs],
    }
    if scene_diff is not None:
        data["scene"] = scene_diff.to_json()
    return Comparison(
        body=body,
        before_tick=before_tick,
        after_tick=after_tick,
        arms=arm_diffs,
        scene=scene_diff,
        text=text,
        data=data,
        image=image,
    )


def _compare_arm(
    arm: str,
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    arm_record: Any,
) -> ArmDiff:
    """Kinematic, target-error, and gripper comparison for one arm."""
    before_pose = tuple(float(v) for v in before["ee_pose"])
    after_pose = tuple(float(v) for v in after["ee_pose"])
    delta_xyz = np.asarray(after_pose[:3]) - np.asarray(before_pose[:3])
    translation_cm = float(np.linalg.norm(delta_xyz) * 100.0)
    rotation_deg = _rotation_angle_deg(before_pose, after_pose)
    before_gripper = float(before["gripper"])
    after_gripper = float(after["gripper"])
    gripper_delta = after_gripper - before_gripper

    action = arm_record.action if arm_record is not None else None
    action_type = action.action_type if action is not None else None
    action_status = str(action.status) if action is not None else None
    action_result = action.result if action is not None else None
    params = action.parameters if action is not None else {}

    target_pose: tuple[float, ...] | None = None
    target_error_cm: float | None = None
    target_error_deg: float | None = None
    reached_target: bool | None = None

    if action_type == "move_ee" and isinstance(params.get("pose"), list) and len(params["pose"]) == 7:
        target_pose = tuple(float(v) for v in params["pose"])
        target_error_cm = float(np.linalg.norm(np.asarray(after_pose[:3]) - np.asarray(target_pose[:3])) * 100.0)
        target_error_deg = _rotation_angle_deg(after_pose, target_pose)
        reached_target = target_error_cm <= POSITION_TOLERANCE_CM and target_error_deg <= ROTATION_TOLERANCE_DEG
    elif action_type is not None and action_type.startswith("ego_move_") and "cm" in params:
        commanded_cm = float(params["cm"])
        target_error_cm = abs(translation_cm - commanded_cm)
        reached_target = target_error_cm <= POSITION_TOLERANCE_CM
    elif action_type is not None and action_type.startswith("ego_rotate_") and "deg" in params:
        commanded_deg = float(params["deg"])
        target_error_deg = abs(rotation_deg - commanded_deg)
        reached_target = target_error_deg <= ROTATION_TOLERANCE_DEG

    gripper_note = _describe_gripper(action_type, params, before_gripper, after_gripper, gripper_delta)
    return ArmDiff(
        arm=arm,
        translation_cm=translation_cm,
        rotation_deg=rotation_deg,
        delta_xyz_cm=(float(delta_xyz[0] * 100.0), float(delta_xyz[1] * 100.0), float(delta_xyz[2] * 100.0)),
        before_gripper=before_gripper,
        after_gripper=after_gripper,
        gripper_delta=gripper_delta,
        gripper_note=gripper_note,
        action_type=action_type,
        action_status=action_status,
        action_result=action_result,
        target_error_cm=target_error_cm,
        target_error_deg=target_error_deg,
        reached_target=reached_target,
        before_pose=before_pose,
        after_pose=after_pose,
        target_pose=target_pose,
    )


def _describe_gripper(
    action_type: str | None,
    params: Mapping[str, Any],
    before: float,
    after: float,
    delta: float,
) -> str:
    """Objective description of the gripper reading change and implied finger gap."""
    closing_command = (
        (action_type == "set_gripper" and float(params.get("gripper", 1.0)) < 0.5)
        or (action_type in {"move_ee", "move_joints"} and params.get("gripper") is not None and float(params["gripper"]) < 0.5)
    )
    if closing_command or delta <= -0.05:
        gap_cm = max(0.0, 10.8 * after - 2.0)
        if after > EMPTY_GRIPPER_THRESHOLD:
            return (
                f"closed from {before:.{DECIMALS}f} to {after:.{DECIMALS}f} "
                f"(above empty-close ~{EMPTY_GRIPPER_THRESHOLD:.2f}, est. gap {gap_cm:.1f} cm; likely holding an object)"
            )
        return (
            f"closed from {before:.{DECIMALS}f} to {after:.{DECIMALS}f} "
            f"(near empty-close <= {EMPTY_GRIPPER_THRESHOLD:.2f}; likely empty grasp)"
        )
    if delta >= 0.05:
        return f"opened from {before:.{DECIMALS}f} to {after:.{DECIMALS}f}"
    return f"unchanged at {after:.{DECIMALS}f} (delta {delta:+.{DECIMALS}f})"


def _compare_scene(
    camera: str,
    before_rgb: np.ndarray,
    after_rgb: np.ndarray,
    before_depth: np.ndarray | None,
    after_depth: np.ndarray | None,
    before_cam: Mapping[str, Any],
    after_cam: Mapping[str, Any],
    arm_diffs: tuple[ArmDiff, ...],
    *,
    is_wrist_camera: bool,
) -> SceneDiff:
    """Detect visual and depth changes between two frames of `camera`."""
    if is_wrist_camera:
        return SceneDiff(
            camera=camera,
            is_wrist_camera=True,
            changed_ratio=0.0,
            bbox=None,
            centroid_shift_px=None,
            mean_depth_change_cm=None,
            max_depth_change_cm=None,
            note="wrist camera moves with the arm; global frame-difference object tracking skipped",
        )
    if before_rgb.shape != after_rgb.shape:
        return SceneDiff(
            camera=camera,
            is_wrist_camera=False,
            changed_ratio=0.0,
            bbox=None,
            centroid_shift_px=None,
            mean_depth_change_cm=None,
            max_depth_change_cm=None,
            note="frame resolution changed between ticks",
        )

    height, width = before_rgb.shape[:2]
    rgb_diff = np.abs(after_rgb.astype(np.float32) - before_rgb.astype(np.float32)).mean(axis=-1)
    changed = rgb_diff >= _RGB_DIFF_THRESHOLD

    depth_delta: np.ndarray | None = None
    valid_depth: np.ndarray | None = None
    if before_depth is not None and after_depth is not None and before_depth.shape == (height, width) and after_depth.shape == (height, width):
        valid_depth = np.isfinite(before_depth) & np.isfinite(after_depth) & (before_depth > 0) & (after_depth > 0)
        depth_delta = np.where(valid_depth, after_depth - before_depth, 0.0)
        changed |= valid_depth & (np.abs(depth_delta) >= _DEPTH_DIFF_THRESHOLD_M)

    # Mask out small disks right at the projected end-effector points so arm-only motion is separated when possible.
    ee_mask = np.zeros((height, width), dtype=np.uint8)
    for diff in arm_diffs:
        for pose, cam in ((diff.before_pose, before_cam), (diff.after_pose, after_cam)):
            pixel = _project_point(pose[:3], cam["intrinsics"], cam["extrinsics"], width, height)
            if pixel is not None:
                cv2.circle(ee_mask, (round(pixel[0]), round(pixel[1])), _EE_MASK_RADIUS, 1, -1)
    object_changed = changed & (ee_mask == 0)
    mask_u8 = (object_changed.astype(np.uint8)) * 255
    kernel = np.ones((5, 5), np.uint8)
    mask_u8 = cv2.morphologyEx(mask_u8, cv2.MORPH_OPEN, kernel)
    mask_u8 = cv2.morphologyEx(mask_u8, cv2.MORPH_CLOSE, kernel)

    total_changed = int((mask_u8 > 0).sum())
    changed_ratio = total_changed / float(height * width)
    if changed_ratio < _MIN_CHANGE_RATIO or total_changed < _MIN_REGION_PIXELS:
        return SceneDiff(
            camera=camera,
            is_wrist_camera=False,
            changed_ratio=changed_ratio,
            bbox=None,
            centroid_shift_px=None,
            mean_depth_change_cm=None,
            max_depth_change_cm=None,
            note="no significant scene/object change outside the end effector",
        )

    num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(mask_u8, connectivity=8)
    if num_labels <= 1:
        return SceneDiff(
            camera=camera,
            is_wrist_camera=False,
            changed_ratio=changed_ratio,
            bbox=None,
            centroid_shift_px=None,
            mean_depth_change_cm=None,
            max_depth_change_cm=None,
            note="no contiguous scene/object change region found",
        )
    largest = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
    x, y, w, h, area = (int(stats[largest, i]) for i in range(5))
    if area < _MIN_REGION_PIXELS:
        return SceneDiff(
            camera=camera,
            is_wrist_camera=False,
            changed_ratio=changed_ratio,
            bbox=None,
            centroid_shift_px=None,
            mean_depth_change_cm=None,
            max_depth_change_cm=None,
            note="only minor pixel noise detected outside the end effector",
        )
    bbox = (x, y, x + w, y + h)
    region = labels == largest

    # Estimate appearance centroid shift inside the bounding box between before and after frames.
    centroid_shift = _estimate_box_shift(before_rgb[y : y + h, x : x + w], after_rgb[y : y + h, x : x + w])

    mean_depth_cm: float | None = None
    max_depth_cm: float | None = None
    if depth_delta is not None and valid_depth is not None:
        region_valid = region & valid_depth
        if np.any(region_valid):
            vals = depth_delta[region_valid] * 100.0
            mean_depth_cm = float(vals.mean())
            max_depth_cm = float(vals[np.argmax(np.abs(vals))])

    parts = [f"changed region covers {changed_ratio * 100:.1f}% of frame at bbox {list(bbox)}"]
    if centroid_shift is not None:
        parts.append(f"intensity centroid shifted ({centroid_shift[0]:+.1f}, {centroid_shift[1]:+.1f}) px")
    if mean_depth_cm is not None:
        parts.append(f"depth change mean {mean_depth_cm:+.1f} cm (max {max_depth_cm:+.1f} cm)")
    return SceneDiff(
        camera=camera,
        is_wrist_camera=False,
        changed_ratio=changed_ratio,
        bbox=bbox,
        centroid_shift_px=centroid_shift,
        mean_depth_change_cm=mean_depth_cm,
        max_depth_change_cm=max_depth_cm,
        note="; ".join(parts),
    )


def _render_comparison(
    body: str,
    camera: str,
    before_tick: int,
    after_tick: int,
    before_rgb: np.ndarray,
    after_rgb: np.ndarray,
    before_cam: Mapping[str, Any],
    after_cam: Mapping[str, Any],
    arm_diffs: tuple[ArmDiff, ...],
    scene_diff: SceneDiff,
) -> Image.Image:
    """Side-by-side annotated comparison image of `before_rgb` and `after_rgb`."""
    left_img = Image.fromarray(before_rgb).convert("RGB")
    right_img = Image.fromarray(after_rgb).convert("RGB")
    width, height = left_img.size
    left_draw = ImageDraw.Draw(left_img)
    right_draw = ImageDraw.Draw(right_img)

    for diff in arm_diffs:
        p_before = _project_point(diff.before_pose[:3], before_cam["intrinsics"], before_cam["extrinsics"], width, height)
        p_after = _project_point(diff.after_pose[:3], after_cam["intrinsics"], after_cam["extrinsics"], width, height)
        if p_before is not None:
            _draw_point(left_draw, p_before, "cyan", f"{diff.arm} start")
        if p_before is not None and p_after is not None:
            dist_px = math.hypot(p_after[0] - p_before[0], p_after[1] - p_before[1])
            label = f"{diff.arm}: {diff.translation_cm:.1f}cm, {diff.rotation_deg:.1f}deg"
            if dist_px >= 4.0:
                _draw_arrow(right_draw, p_before, p_after, "cyan", label)
            else:
                _draw_point(right_draw, p_after, "cyan", label)
        elif p_after is not None:
            _draw_point(right_draw, p_after, "cyan", f"{diff.arm}: {diff.translation_cm:.1f}cm")

        if diff.target_pose is not None:
            p_target = _project_point(diff.target_pose[:3], after_cam["intrinsics"], after_cam["extrinsics"], width, height)
            if p_target is not None:
                err_label = f"target (err {diff.target_error_cm:.1f}cm)" if diff.target_error_cm is not None else "target"
                _draw_point(right_draw, p_target, "lime", err_label, below=True)

    if scene_diff.bbox is not None:
        x0, y0, x1, y1 = scene_diff.bbox
        right_draw.rectangle((x0, y0, x1, y1), outline="yellow", width=_LINE_WIDTH)
        box_label = f"change {scene_diff.changed_ratio * 100:.1f}%"
        if scene_diff.mean_depth_change_cm is not None:
            box_label += f", dz {scene_diff.mean_depth_change_cm:+.1f}cm"
        label_y = y0 - _FONT_SIZE - _PADDING if y0 >= _FONT_SIZE + _PADDING else y1 + _PADDING
        _write(right_draw, (x0, label_y), box_label, "yellow")

    header_h = _FONT_SIZE + 2 * _PADDING
    footer_lines = _footer_lines(arm_diffs, scene_diff)
    footer_h = len(footer_lines) * (_FONT_SIZE + 4) + 2 * _PADDING
    canvas_w = width * 2 + _GAP
    canvas_h = header_h + height + footer_h
    canvas = Image.new("RGB", (canvas_w, canvas_h), _BACKGROUND)
    draw = ImageDraw.Draw(canvas)

    _write(draw, (_PADDING, _PADDING), f"{body} / {camera} - Before (tick {before_tick})", "white")
    _write(draw, (width + _GAP + _PADDING, _PADDING), f"{body} / {camera} - After (tick {after_tick})", "white")
    canvas.paste(left_img, (0, header_h))
    canvas.paste(right_img, (width + _GAP, header_h))

    y_cursor = header_h + height + _PADDING
    for line in footer_lines:
        _write(draw, (_PADDING, y_cursor), line, "white")
        y_cursor += _FONT_SIZE + 4
    return canvas


def _format_summary(
    body: str,
    before_tick: int,
    after_tick: int,
    arm_diffs: tuple[ArmDiff, ...],
    scene_diff: SceneDiff | None,
) -> str:
    """Concise, objective summary of what changed between `before_tick` and `after_tick`."""
    lines = [f"Before-after comparison for body {body!r} (tick {before_tick} -> {after_tick}):"]
    for diff in arm_diffs:
        action_part = ""
        if diff.action_type is not None:
            action_part = f" after {diff.action_type} ({diff.action_status})"
        dx, dy, dz = diff.delta_xyz_cm
        line = (
            f"- {diff.arm}{action_part}: EE moved {diff.translation_cm:.2f} cm "
            f"(dx={dx:+.2f}, dy={dy:+.2f}, dz={dz:+.2f} cm), rotated {diff.rotation_deg:.1f} deg"
        )
        if diff.target_error_cm is not None and diff.target_error_deg is not None:
            reached = "within tolerance" if diff.reached_target else "off target"
            line += f"; target error {diff.target_error_cm:.2f} cm / {diff.target_error_deg:.1f} deg ({reached})"
        elif diff.target_error_cm is not None:
            reached = "within tolerance" if diff.reached_target else "off target"
            line += f"; command error {diff.target_error_cm:.2f} cm ({reached})"
        elif diff.target_error_deg is not None:
            reached = "within tolerance" if diff.reached_target else "off target"
            line += f"; command error {diff.target_error_deg:.1f} deg ({reached})"
        line += f"; gripper {diff.gripper_note}."
        lines.append(line)
    if scene_diff is not None:
        lines.append(f"- scene ({scene_diff.camera}): {scene_diff.note}.")
    return "\n".join(lines)


def _footer_lines(arm_diffs: tuple[ArmDiff, ...], scene_diff: SceneDiff) -> list[str]:
    lines: list[str] = []
    for diff in arm_diffs:
        action = diff.action_type or "no action"
        err = f", err {diff.target_error_cm:.1f}cm" if diff.target_error_cm is not None else ""
        lines.append(
            f"{diff.arm} [{action}]: dEE {diff.translation_cm:.1f}cm / {diff.rotation_deg:.1f}deg{err} | "
            f"gripper {diff.before_gripper:.2f}->{diff.after_gripper:.2f}"
        )
    if scene_diff.bbox is not None:
        parts = [f"{scene_diff.changed_ratio * 100:.1f}% changed at {list(scene_diff.bbox)}"]
        if scene_diff.mean_depth_change_cm is not None:
            parts.append(f"dz {scene_diff.mean_depth_change_cm:+.1f}cm (max {scene_diff.max_depth_change_cm:+.1f}cm)")
        scene_line = ", ".join(parts)
    else:
        scene_line = scene_diff.note
    lines.append(f"Scene ({scene_diff.camera}): {scene_line}")
    return lines


def _rotation_angle_deg(pose_a: tuple[float, ...], pose_b: tuple[float, ...]) -> float:
    """Angle in degrees between the orientations of two [x, y, z, qw, qx, qy, qz] poses."""
    rot_a = pose_matrix(pose_a)[:3, :3]
    rot_b = pose_matrix(pose_b)[:3, :3]
    cosine = float(np.clip((np.trace(rot_a.T @ rot_b) - 1.0) / 2.0, -1.0, 1.0))
    return math.degrees(math.acos(cosine))


def _load_depth(path: str | None) -> np.ndarray | None:
    if path is None:
        return None
    with np.load(path) as archive:
        return np.asarray(archive["depth"], dtype=np.float32)


def _project_point(
    point_body: tuple[float, ...],
    intrinsics: Any,
    extrinsics: Any,
    width: int,
    height: int,
) -> tuple[float, float] | None:
    """Project a 3D point in the body's frame onto image pixels (u, v); None if behind or outside the camera."""
    to_cam = np.linalg.inv(np.asarray(extrinsics, dtype=float))
    p_cam = (to_cam @ np.array([point_body[0], point_body[1], point_body[2], 1.0]))[:3]
    if p_cam[2] <= 1e-4:
        return None
    k = np.asarray(intrinsics, dtype=float)
    u = float(k[0, 0] * p_cam[0] / p_cam[2] + k[0, 2])
    v = float(k[1, 1] * p_cam[1] / p_cam[2] + k[1, 2])
    if not (0.0 <= u < width and 0.0 <= v < height):
        return None
    return (u, v)


def _estimate_box_shift(before_patch: np.ndarray, after_patch: np.ndarray) -> tuple[float, float] | None:
    """Weighted intensity centroid shift (dx, dy) in pixels inside a changed bounding box."""
    diff = np.abs(after_patch.astype(np.float32) - before_patch.astype(np.float32)).mean(axis=-1)
    before_gray = before_patch.mean(axis=-1).astype(np.float32)
    after_gray = after_patch.mean(axis=-1).astype(np.float32)
    w_before = np.maximum(0.0, diff * (before_gray + 1.0))
    w_after = np.maximum(0.0, diff * (after_gray + 1.0))
    s_before, s_after = float(w_before.sum()), float(w_after.sum())
    if s_before < 1e-3 or s_after < 1e-3:
        return None
    ys, xs = np.indices(diff.shape, dtype=np.float32)
    cx_b, cy_b = float((xs * w_before).sum() / s_before), float((ys * w_before).sum() / s_before)
    cx_a, cy_a = float((xs * w_after).sum() / s_after), float((ys * w_after).sum() / s_after)
    return (cx_a - cx_b, cy_a - cy_b)


def _draw_point(
    draw: ImageDraw.ImageDraw,
    xy: tuple[float, float],
    color: str,
    label: str | None = None,
    *,
    below: bool = False,
) -> None:
    x, y = xy
    dot = (x - _POINT_RADIUS, y - _POINT_RADIUS, x + _POINT_RADIUS, y + _POINT_RADIUS)
    draw.ellipse(dot, fill=color, outline="black", width=1)
    if label:
        label_pos = (x - _POINT_RADIUS, y + _POINT_RADIUS + _PADDING) if below else (x + _POINT_RADIUS + _PADDING, y - _FONT_SIZE / 2)
        _write(draw, label_pos, label, color)


def _draw_arrow(
    draw: ImageDraw.ImageDraw,
    start: tuple[float, float],
    end: tuple[float, float],
    color: str,
    label: str | None = None,
) -> None:
    x0, y0 = start
    x1, y1 = end
    draw.line([start, end], fill=color, width=_LINE_WIDTH)
    angle = math.atan2(y1 - y0, x1 - x0)
    head = [
        (x1 - _ARROW_HEAD * math.cos(angle + turn), y1 - _ARROW_HEAD * math.sin(angle + turn))
        for turn in (0.45, -0.45)
    ]
    draw.polygon([(x1, y1), *head], fill=color)
    if label:
        lx = min(x0, x1)
        ly = max(_PADDING, min(y0, y1) - _FONT_SIZE - _PADDING)
        _write(draw, (lx, ly), label, color)


def _write(draw: ImageDraw.ImageDraw, xy: tuple[float, float], text: str, color: str) -> None:
    red, green, blue = ImageColor.getrgb(color)[:3]
    outline = "black" if 0.299 * red + 0.587 * green + 0.114 * blue > 128 else "white"
    draw.text(xy, text, fill=color, font=_FONT, stroke_width=2, stroke_fill=outline)
