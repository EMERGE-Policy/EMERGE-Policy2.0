"""Measure gripper motion and show RGB-D changes from two immutable snapshots.

Visual changes use the largest depth-change region in each direction. Treat the two regions as
possible object motion, since a moving gripper, occlusion or simultaneous actions can also produce them.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import acos, degrees
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from robot import RobotClient
from robot.base.client import ActionCompletion
from robot.base.protocol.actions import Status

# Ignore depth differences up to 2 cm and isolated patches smaller than 32 pixels.
_DEPTH_CHANGE = 0.02
_MIN_REGION = 32
# Suppress pixel comparisons if camera calibration changed between these snapshots.
_CALIBRATION_TOLERANCE = 1e-5
_FONT = ImageFont.load_default(size=16)
_OLD, _NEW = "#f4ab5f", "#5fe8d8"


@dataclass(frozen=True, slots=True)
class _Region:
    box: tuple[int, int, int, int]
    centre: tuple[int, int]
    point: np.ndarray


def compare(
    robot: RobotClient, completion: ActionCompletion, camera: str,
    empty_gripper: float | None, gripper_tolerance: float,
) -> tuple[str, Image.Image | None, dict[str, Any]]:
    """Return evidence about one execution, with centimetres and degrees in the body's frame."""
    action = completion.action
    before_tick, after_tick = completion.before_tick, completion.after_tick
    body, arm = robot.body, completion.arm
    report = {
        "body": body, "arm": arm, "action_id": action.id, "action_type": action.action_type,
        "status": action.status.value, "before_tick": before_tick, "after_tick": after_tick,
    }
    before = robot.read_state(before_tick)
    after = robot.read_state(after_tick)
    heading = f"{body}/{arm} {action.action_type} ({action.id}, {action.status}): ticks {before_tick} -> {after_tick}."
    if before is None or after is None or arm not in before["arms"] or arm not in after["arms"]:
        return f"{heading} Comparison unavailable: missing arm state.", None, report

    previous, current = before["arms"][arm], after["arms"][arm]
    start_pose, end_pose = (np.asarray(state["ee_pose"]) for state in (previous, current))
    delta = (end_pose[:3] - start_pose[:3]) * 100
    distance = float(np.linalg.norm(delta))
    angle = _angle(start_pose[3:], end_pose[3:])
    before_gripper, after_gripper = previous["gripper"], current["gripper"]
    hint = "not_applicable"
    if action.parameters.get("gripper") == 0 and action.status == Status.COMPLETED:
        hint = "uncalibrated"
        if empty_gripper is not None:
            residual = after_gripper - empty_gripper
            if residual > gripper_tolerance:
                hint = "possible_contact"
            elif abs(residual) <= gripper_tolerance:
                hint = "likely_empty"
            else:
                hint = "below_calibration"
    report.update(
        displacement_cm=delta.tolist(), distance_cm=distance, rotation_deg=angle,
        before_gripper=before_gripper, after_gripper=after_gripper, grasp_hint=hint,
    )
    motion = f"Gripper moved {distance:.2f} cm and rotated {angle:.1f} deg"
    if action.action_type == "move_ee":
        try:
            target = np.asarray(action.parameters.get("pose"), dtype=float)
        except (TypeError, ValueError):
            target = np.array([])
        if target.shape == (7,) and np.isfinite(target).all() and np.linalg.norm(target[3:]) > 1e-6:
            position_error = float(np.linalg.norm(end_pose[:3] - target[:3]) * 100)
            angle_error = _angle(end_pose[3:], target[3:])
            report.update(target_error_cm=position_error, target_error_deg=angle_error)
            motion += f" (target error {position_error:.2f} cm, {angle_error:.1f} deg)"
    closing = f"Opening {before_gripper:.2f} -> {after_gripper:.2f}"
    closing += {
        "uncalibrated": "; no empty-gripper calibration",
        "possible_contact": "; possible contact after full close",
        "likely_empty": "; likely empty after full close",
        "below_calibration": "; reading below the calibrated range",
    }.get(hint, "")

    visual, image, shift = _visual(robot, camera, before_tick, after_tick, motion, closing)
    report.update(camera=camera, apparent_shift_cm=shift)
    result = f" Driver: {action.result}" if action.result else ""
    return f"{heading} {motion}. {closing}. {visual}{result}", image, report


def _angle(start: np.ndarray, end: np.ndarray) -> float:
    # q and -q represent the same orientation. Take the shorter rotation.
    similarity = abs(float(np.dot(start, end))) / (np.linalg.norm(start) * np.linalg.norm(end))
    return degrees(2 * acos(min(1.0, similarity)))


def _visual(
    robot: RobotClient, camera: str, before_tick: int, after_tick: int, motion: str, closing: str,
) -> tuple[str, Image.Image | None, float | None]:
    """Render both images and measure candidate displacement only in a fixed camera's common pixels."""
    before, after = (robot.read_observation(tick) for tick in (before_tick, after_tick))
    if before is None or after is None or any(camera not in obs["cameras"] for obs in (before, after)):
        return "Visual comparison unavailable: camera observations missing.", None, None
    old, new = (obs["cameras"][camera] for obs in (before, after))
    try:
        with Image.open(old["image"]) as rgb:
            left = rgb.convert("RGB")
        with Image.open(new["image"]) as rgb:
            right = rgb.convert("RGB")
    except OSError:
        return "Visual comparison unavailable: RGB image could not be read.", None, None

    regions: tuple[_Region | None, _Region | None] = (None, None)
    shift = None
    if left.size != right.size or any(
        not np.allclose(old[key], new[key], atol=_CALIBRATION_TOLERANCE, rtol=0)
        for key in ("extrinsics", "intrinsics")
    ):
        visual = "Depth change unavailable: camera viewpoint or image size changed."
    elif old["depth"] is None or new["depth"] is None:
        visual = "Depth change unavailable: missing depth."
    else:
        try:
            with np.load(old["depth"]) as archive:
                depth_before = archive["depth"]
            with np.load(new["depth"]) as archive:
                depth_after = archive["depth"]
        except (OSError, ValueError, KeyError):
            visual = "Depth change unavailable: depth could not be read."
        else:
            visual, regions, shift = _depth_change(depth_before, depth_after, old["intrinsics"], left.size)

    image = _draw(left, right, before_tick, after_tick, camera, motion, closing, visual, regions)
    return visual, image, shift


def _depth_change(
    before: np.ndarray, after: np.ndarray, intrinsics: list[list[float]], size: tuple[int, int],
) -> tuple[str, tuple[_Region | None, _Region | None], float | None]:
    if before.shape != (size[1], size[0]) or after.shape != before.shape:
        return "Depth change unavailable: RGB and depth sizes differ.", (None, None), None
    valid = np.isfinite(before) & np.isfinite(after) & (before > 0) & (after > 0)
    if not valid.any():
        return "Depth change unavailable: no shared valid depth.", (None, None), None
    delta = np.subtract(after, before, where=valid, out=np.zeros_like(before))
    old = _largest_region(delta > _DEPTH_CHANGE, before, np.asarray(intrinsics))
    new = _largest_region(delta < -_DEPTH_CHANGE, after, np.asarray(intrinsics))
    if old is None and new is None:
        return "No depth-change region above threshold.", (old, new), None
    if old is None or new is None:
        return "One depth-change region; object displacement indeterminate.", (old, new), None
    # Both points are in the same fixed camera frame, so the distance is also valid in the body's frame.
    shift = float(np.linalg.norm(new.point - old.point) * 100)
    return f"Candidate foreground shift: {shift:.2f} cm (untracked).", (old, new), shift


def _largest_region(mask: np.ndarray, depth: np.ndarray, intrinsics: np.ndarray) -> _Region | None:
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8))
    if count <= 1:
        return None
    label = int(np.argmax(stats[1:, cv2.CC_STAT_AREA])) + 1
    x, y, width, height, area = map(int, stats[label])
    if area < _MIN_REGION:
        return None
    v, u = np.nonzero(labels == label)
    d = depth[v, u]
    fx, fy = intrinsics[0, 0], intrinsics[1, 1]
    cx, cy = intrinsics[0, 2], intrinsics[1, 2]
    point = np.array([np.median((u - cx) * d / fx), np.median((v - cy) * d / fy), np.median(d)])
    return _Region((x, y, x + width - 1, y + height - 1), (round(np.median(u)), round(np.median(v))), point)


def _draw(
    left: Image.Image, right: Image.Image, before_tick: int, after_tick: int, camera: str,
    motion: str, closing: str, visual: str, regions: tuple[_Region | None, _Region | None],
) -> Image.Image:
    old, new = regions
    gap, top = 12, 38
    lines = (motion, closing, visual)
    width = max(left.width + right.width + gap, int(max(_FONT.getlength(line) for line in lines)) + 25)
    bottom = top + max(left.height, right.height)
    if old is not None:
        ImageDraw.Draw(left).rectangle(old.box, outline=_OLD, width=3)
    if old is not None and new is not None and old.centre != new.centre:
        arrow = np.asarray(right).copy()
        cv2.arrowedLine(arrow, old.centre, new.centre, (244, 171, 95), 2, cv2.LINE_AA, tipLength=0.2)
        right = Image.fromarray(arrow)
    if new is not None:
        ImageDraw.Draw(right).rectangle(new.box, outline=_NEW, width=3)
    card = Image.new("RGB", (width, bottom + 82), "#152638")
    card.paste(left, (0, top))
    card.paste(right, (left.width + gap, top))
    draw = ImageDraw.Draw(card)
    draw.text((12, 10), f"Before | tick {before_tick} | {camera}", fill=_OLD, font=_FONT)
    draw.text((left.width + gap + 12, 10), f"After | tick {after_tick} | {camera}", fill=_NEW, font=_FONT)
    for index, line in enumerate(lines):
        draw.text((12, bottom + 9 + index * 23), line, fill="white", font=_FONT)
    return card
