"""Compare two ticks of one arm. Visual changes refer to a patch in a fixed camera, in image coordinates."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import cv2
import numpy as np
from PIL import Image


@dataclass(frozen=True, slots=True)
class Snapshot:
    """The arm and camera at one tick, with depth in metres."""

    tick: int
    pose: list[float]
    gripper: float
    rgb: np.ndarray
    depth: np.ndarray | None
    intrinsics: np.ndarray
    extrinsics: np.ndarray

    @classmethod
    def read(cls, state: dict[str, Any], observation: dict[str, Any], arm: str, camera: str) -> Snapshot:
        """Use RobotClient.read_state and read_observation results for the same tick."""
        if state["tick"] != observation["tick"]:
            raise ValueError("state and observation must come from the same tick")
        entry = observation["cameras"][camera]
        with Image.open(entry["image"]) as image:
            rgb = np.asarray(image.convert("RGB"))
        depth = None
        if entry["depth"] is not None:
            with np.load(entry["depth"]) as archive:
                depth = archive["depth"]
            if depth.shape != rgb.shape[:2]:
                raise ValueError("depth and RGB dimensions must match")
        measured = state["arms"][arm]
        return cls(state["tick"], measured["ee_pose"], measured["gripper"], rgb, depth,
                   np.asarray(entry["intrinsics"]), np.asarray(entry["extrinsics"]))


@dataclass(frozen=True, slots=True)
class Comparison:
    """Measured motion and evidence at the original target box (left, top, right, bottom, exclusive ends)."""

    before: Snapshot
    after: Snapshot
    delta_cm: tuple[float, float, float]
    rotation_deg: float
    box: tuple[int, int, int, int]
    rgb_changed: float | None
    depth_changed: float | None
    shift_px: tuple[int, int] | None
    goal_error: str

    @property
    def distance_cm(self) -> float:
        return float(np.linalg.norm(self.delta_cm))

    @property
    def summary(self) -> str:
        a, b = self.before, self.after
        motion = (f"Ticks {a.tick} to {b.tick}: end effector moved {self.distance_cm:.2f} cm, "
                  f"rotated {self.rotation_deg:.1f} deg, opening {a.gripper:.0%} to {b.gripper:.0%}.")
        if self.goal_error:
            motion += f" {self.goal_error}."
        if self.rgb_changed is None:
            return motion + " View changed, visual comparison unavailable."
        depth = "unavailable" if self.depth_changed is None else f"{self.depth_changed:.1%}"
        shift = "uncertain" if self.shift_px is None else f"{self.shift_px} px"
        return motion + f" Original patch: RGB change {self.rgb_changed:.1%}, depth change {depth}, shift {shift}."


def _motion(start: list[float], end: list[float]) -> tuple[tuple[float, float, float], float]:
    """Translation in centimetres and shortest rotation in degrees, independent of quaternion sign."""
    poses = np.asarray([start, end], dtype=float)
    if poses.shape != (2, 7) or not np.isfinite(poses).all():
        raise ValueError("each pose must contain seven finite values")
    delta = (poses[1, :3] - poses[0, :3]) * 100
    xyz = (float(delta[0]), float(delta[1]), float(delta[2]))
    q = poses[:, 3:]
    norms = np.linalg.norm(q, axis=1)
    if np.any(norms == 0):
        raise ValueError("pose quaternion must be nonzero")
    a, b = q / norms[:, None]
    angle = float(np.degrees(2 * np.arccos(min(1.0, abs(a @ b)))))
    return xyz, angle


def compare(
    before: Snapshot, after: Snapshot, box: tuple[int, int, int, int], *,
    target_pose: list[float] | None = None, target_gripper: float | None = None,
) -> Comparison:
    """Compare one arm and camera. Supply targets only for a completed action on this arm."""
    if after.tick <= before.tick:
        raise ValueError("use a later tick for the second snapshot")
    left, top, right, bottom = box
    h, w = before.rgb.shape[:2]
    if not (0 <= left < right <= w and 0 <= top < bottom <= h):
        raise ValueError(f"target box {box!r} must lie inside the {w}x{h} image")
    xyz, angle = _motion(before.pose, after.pose)
    errors = []
    if target_pose is not None:
        offset, rotation = _motion(target_pose, after.pose)
        errors.append(f"Pose error {np.linalg.norm(offset):.2f} cm / {rotation:.1f} deg")
    if target_gripper is not None:
        if not 0 <= target_gripper <= 1:
            raise ValueError("target opening must be between 0 and 1")
        errors.append(f"Opening minus command {(after.gripper - target_gripper) * 100:+.1f} percentage points")
    goal_error = "    ".join(errors)
    if (before.rgb.shape != after.rgb.shape
            or not np.allclose(before.intrinsics, after.intrinsics, rtol=0, atol=1e-6)
            or not np.allclose(before.extrinsics, after.extrinsics, rtol=0, atol=1e-6)):
        return Comparison(before, after, xyz, angle, box, None, None, None, goal_error)

    region = np.s_[top:bottom, left:right]
    patch = before.rgb[region]
    # Ignore minor JPEG noise and depth jitter. Missing measurements are not evidence of motion.
    rgb_changed = float((cv2.absdiff(patch, after.rgb[region]).max(axis=2) > 25).mean())
    depth_changed = None
    if before.depth is not None and after.depth is not None:
        d0, d1 = before.depth[region], after.depth[region]
        valid = np.isfinite(d0) & np.isfinite(d1) & (d0 > 0) & (d1 > 0)
        if valid.any():
            depth_changed = float((np.abs(d1[valid] - d0[valid]) > 0.01).mean())

    # An equally good match elsewhere makes the displacement ambiguous.
    shift = None
    if patch.shape != before.rgb.shape and patch.std(axis=(0, 1)).max() >= 8:
        scores = cv2.matchTemplate(after.rgb, patch, cv2.TM_CCOEFF_NORMED)
        _, best, _, (x, y) = cv2.minMaxLoc(scores)
        rx, ry = (right - left) // 2, (bottom - top) // 2
        scores[max(0, y - ry):y + ry + 1, max(0, x - rx):x + rx + 1] = -1
        if best >= 0.8 and best - scores.max() >= 0.05:
            shift = (x - left, y - top)
    return Comparison(before, after, xyz, angle, box, rgb_changed, depth_changed, shift, goal_error)
