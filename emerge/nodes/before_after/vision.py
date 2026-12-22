"""Local RGB-D evidence, never a semantic object label or the episode's ground truth.

Compare only a common fixed view. Mask the fingers in both images when their meshes are available.
Find distinctive patches at the pre-action grasp point, check each match in reverse, and lift both
ends with their own measured depth. A split vote or an unseen surface must not read as zero motion.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import cv2
import numpy as np
from PIL import Image
from pydantic import BaseModel, ConfigDict

from emerge.nodes.grasp_preview.gripper import Gripper
from robot.base.protocol.frames import pose_matrix

# Metres around the grasp centre to search for the surface; pixels each side of a patch centre.
_RADIUS = 0.09
_PATCH = 9
# Three independent matches agreeing to within 8 mm are the least evidence we report.
_MIN_MATCHES = 3
_AGREEMENT = 0.008


class Evidence(BaseModel):
    """Visible surface translation, with the supporting and eligible correspondence counts."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    state: Literal["stationary", "co_moving", "moved", "unknown"] = "unknown"
    reason: str
    matches: int = 0
    inliers: int = 0
    delta_cm: tuple[float, float, float] | None = None
    distance_cm: float | None = None
    rgb_change: float | None = None
    depth_change: float | None = None


@dataclass(frozen=True, slots=True)
class View:
    """One RGB image and registered geometry, with the grasp centre projected for drawing."""

    rgb: np.ndarray
    pixel: tuple[float, float] | None
    xyz: np.ndarray | None
    valid: np.ndarray | None


def view(camera: dict[str, Any], arms: dict[str, Any], grippers: dict[str, Any], arm: str) -> View:
    """Read one snapshot. An RGB-only camera can still show the measured end effector."""
    with Image.open(camera["image"]) as image:
        rgb = np.asarray(image.convert("RGB"))
    k = np.asarray(camera["intrinsics"], dtype=float)
    to_body = np.asarray(camera["extrinsics"], dtype=float)
    to_camera = np.linalg.inv(to_body)
    p = k @ (to_camera @ [*arms[arm]["ee_pose"][:3], 1])[:3]
    pixel = tuple(p[:2] / p[2]) if p[2] > 0 else None
    if not camera["depth"] or not Path(camera["depth"]).is_file():
        return View(rgb, pixel, None, None)
    with np.load(camera["depth"], allow_pickle=False) as archive:
        depth = archive["depth"]
    if depth.shape != rgb.shape[:2]:
        return View(rgb, pixel, None, None)
    valid = np.isfinite(depth) & (depth > 0)
    for name, parts in grippers.items():
        if parts:
            pose = to_camera @ pose_matrix(arms[name]["ee_pose"])
            own = Gripper(parts, arms[name]["gripper"]).raster(*depth.shape, k, pose)[0] >= 0
            valid &= ~cv2.dilate(own.astype(np.uint8), np.ones((5, 5), np.uint8)).astype(bool)
    v, u = np.indices(depth.shape, dtype=np.float32)
    rays = np.stack(((u - k[0, 2]) / k[0, 0], (v - k[1, 2]) / k[1, 1], np.ones_like(u)), axis=-1)
    xyz = (rays * np.where(valid, depth, 0)[..., None]) @ to_body[:3, :3].T + to_body[:3, 3]
    return View(rgb, pixel, xyz, valid)


def _match(
    source: np.ndarray, target: np.ndarray, x: int, y: int, box: tuple[int, int, int, int]
) -> tuple[int, int] | None:
    """One unambiguous textured patch, in a bounded search window common to both images."""
    r = _PATCH
    left, top, right, bottom = box
    patch = source[y-r:y+r+1, x-r:x+r+1]
    if patch.std() < 8:
        return None
    scores = cv2.matchTemplate(target[top:bottom, left:right], patch, cv2.TM_CCOEFF_NORMED)
    _, best, _, (u, v) = cv2.minMaxLoc(scores)
    if best < 0.82:
        return None
    scores[max(0, v-r):v+r+1, max(0, u-r):u+r+1] = -1
    if scores.max() > best - 0.06:
        return None
    return left + u + r, top + v + r


def track(
    first: View, last: View, start: np.ndarray, end: np.ndarray
) -> tuple[Evidence, tuple[np.ndarray, np.ndarray] | None]:
    """Displacement of a local surface in body coordinates. The caller has checked the camera is fixed."""
    if first.xyz is None or last.xyz is None or first.valid is None or last.valid is None:
        return Evidence(reason="no paired registered depth"), None
    a, b = (cv2.cvtColor(frame.rgb, cv2.COLOR_RGB2GRAY) for frame in (first, last))
    near = first.valid & (np.linalg.norm(first.xyz - start, axis=2) <= _RADIUS)
    overlap = near & last.valid
    if overlap.sum() < 40:
        return Evidence(reason="too little paired depth near grasp"), None
    changes = {
        "rgb_change": float(np.mean(cv2.absdiff(a, b)[overlap] > 20)),
        "depth_change": float(np.mean(np.linalg.norm(last.xyz[overlap] - first.xyz[overlap], axis=1) > 0.01)),
    }
    # Keep the full template away from depth holes and pixels covered by the gripper.
    valid = []
    for frame in (first, last):
        mask = cv2.erode(frame.valid.astype(np.uint8), np.ones((2 * _PATCH + 1,) * 2, np.uint8), borderValue=0)
        valid.append(mask.astype(bool))
    corners = cv2.goodFeaturesToTrack(a, 40, 0.01, _PATCH + 1, mask=(near & valid[0]).astype(np.uint8))
    if corners is None:
        return Evidence(reason="no textured surface", **changes), None
    ys, xs = np.where(near)
    height, width = a.shape
    margin = max(64, min(width, height) // 3)
    box = (max(0, int(xs.min()) - margin), max(0, int(ys.min()) - margin),
           min(width, int(xs.max()) + margin + 1), min(height, int(ys.max()) + margin + 1))
    pairs, shifts = [], []
    for x, y in corners.reshape(-1, 2).astype(int):
        match = _match(a, b, x, y, box)
        if match is None:
            continue
        u, v = match
        if not valid[1][v, u]:
            continue
        reverse = _match(b, a, u, v, box)
        if reverse is None or np.hypot(reverse[0] - x, reverse[1] - y) > 1.5:
            continue
        pairs.append(((x, y), (u, v)))
        shifts.append(last.xyz[v, u] - first.xyz[y, x])
    if len(pairs) < _MIN_MATCHES:
        return Evidence(reason="too few reversible matches", matches=len(pairs), **changes), None
    shifts = np.asarray(shifts)
    centre = np.median(shifts, axis=0)
    inliers = np.linalg.norm(shifts - centre, axis=1) <= _AGREEMENT
    count = int(inliers.sum())
    if count < max(_MIN_MATCHES, 0.65 * len(pairs)):
        return Evidence(reason="inconsistent motion", matches=len(pairs), inliers=count, **changes), None
    delta = np.median(shifts[inliers], axis=0)
    distance = float(np.linalg.norm(delta))
    state = "moved"
    if distance <= _AGREEMENT:
        state = "stationary"
    elif np.linalg.norm(end - start) > _AGREEMENT and np.linalg.norm(delta - (end - start)) <= 0.015:
        state = "co_moving"
    evidence = Evidence(
        state=state, reason="local RGB-D matches", matches=len(pairs), inliers=count,
        delta_cm=tuple(100 * delta), distance_cm=distance * 100, **changes,
    )
    # Draw a real correspondence, rather than a median location that may be in empty space.
    candidates = np.asarray(pairs)[inliers]
    index = 0 if first.pixel is None else np.argmax(np.linalg.norm(candidates[:, 0] - first.pixel, axis=1))
    return evidence, (candidates[index, 0], candidates[index, 1])
