"""Estimate motion of one visible patch near the fingers, using two calibrated RGB-D images."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from zipfile import BadZipFile

import cv2
import numpy as np

from emerge.nodes.grasp_preview.gripper import Gripper

# Distances in metres. A visible patch may be offset from the grasp point by the object's radius.
_NEAR = 0.08
_STILL = 0.008
_FOLLOW_ERROR = 0.02
_MIN_PIXELS = 20


@dataclass
class View:
    """A BGR image and calibration at one stop."""

    image: np.ndarray
    depth: np.ndarray | None
    k: np.ndarray
    camera: np.ndarray

    @classmethod
    def read(cls, record: dict[str, Any]) -> View:
        image = cv2.imread(record["image"])
        if image is None:
            raise ValueError("unreadable image")
        depth = None
        if record.get("depth"):
            try:
                with np.load(record["depth"]) as data:
                    values = data["depth"]
                    if values.shape == image.shape[:2]:
                        depth = values
            except (OSError, ValueError, KeyError, BadZipFile):
                pass
        return cls(image, depth, np.asarray(record["intrinsics"]), np.asarray(record["extrinsics"]))

    def project(self, point: np.ndarray) -> tuple[int, int] | None:
        """Body coordinates to a visible pixel."""
        try:
            x, y, z = self.k @ (np.linalg.inv(self.camera) @ np.r_[point, 1])[:3]
        except (ValueError, np.linalg.LinAlgError):
            return None
        if z > 0 and 0 <= round(x / z) < self.image.shape[1] and 0 <= round(y / z) < self.image.shape[0]:
            return round(x / z), round(y / z)
        return None

    def points(self, pose: np.ndarray, parts: list[dict[str, Any]], opening: float) -> np.ndarray:
        """Back-project depth, excluding missing values and visible gripper triangles."""
        depth = self.depth
        assert depth is not None
        valid = np.isfinite(depth) & (depth > 0)
        if parts:
            hand = Gripper(parts, opening)
            ids, distances, _ = hand.raster(*depth.shape, self.k, np.linalg.inv(self.camera) @ pose)
            rows, cols = np.where(ids >= 0)
            valid[rows, cols] &= depth[rows, cols] < distances[ids[rows, cols]] - 0.006
        y, x = np.indices(depth.shape, dtype=np.float32)
        rays = np.stack((x, y, np.ones_like(x)), axis=2) @ np.linalg.inv(self.k).astype(np.float32).T
        xyz = rays * np.where(valid, depth, np.nan)[..., None]
        return xyz @ self.camera[:3, :3].astype(np.float32).T + self.camera[:3, 3].astype(np.float32)


@dataclass(frozen=True)
class Motion:
    """Two visible surface centroids in body coordinates, or why they could not be matched."""

    note: str
    start: np.ndarray | None = None
    end: np.ndarray | None = None


def _hues(image: np.ndarray) -> np.ndarray:
    """OpenCV hue is cyclic. Low saturation or very dark pixels are unreliable on the hand."""
    hue, saturation, value = cv2.split(cv2.cvtColor(image, cv2.COLOR_BGR2HSV))
    return np.where((saturation >= 75) & (value >= 40), hue.astype(np.int16), -1)


def _patches(hues: np.ndarray, xyz: np.ndarray, color: int) -> list[tuple[int, np.ndarray]]:
    """Find compact regions with similar colour. Reject large backgrounds and mixed depth layers."""
    difference = np.abs(hues - color)
    mask = (hues >= 0) & (np.minimum(difference, 180 - difference) <= 12) & np.isfinite(xyz[..., 2])
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8))
    patches = []
    for index in range(1, count):
        x, y, w, h, size = stats[index]
        if not _MIN_PIXELS <= size <= mask.size * 0.18:
            continue
        box = np.s_[y:y + h, x:x + w]
        points = xyz[box][labels[box] == index]
        center = np.median(points, axis=0)
        if np.percentile(np.linalg.norm(points - center, axis=1), 90) <= _NEAR:
            patches.append((size, center))
    return patches


def estimate(
    views: tuple[View, View], poses: tuple[np.ndarray, np.ndarray],
    parts: list[dict[str, Any]], openings: tuple[float, float],
) -> Motion:
    """Use a distinct coloured surface at the old grasp point or the destination. Never infer motion from the hand alone."""
    a, b = views
    if any(view.depth is None for view in views):
        return Motion("unknown (missing depth)")
    if not np.allclose(a.camera, b.camera, atol=1e-5) or not np.allclose(a.k, b.k):
        return Motion("unknown (camera moved)")
    start, end = (pose[:3, 3] for pose in poses)
    old, new = (v.points(p, parts, g) for v, p, g in zip(views, poses, openings))
    before, after = _hues(a.image), _hues(b.image)
    for anchor in (start, end):
        distances = np.linalg.norm(old - anchor, axis=2)
        nearby = before[(distances <= _NEAR) & (before >= 0)]
        if nearby.size < _MIN_PIXELS:
            continue
        # A tabletop can dominate the histogram. Skip non-compact regions before changing anchors.
        votes = np.bincount(nearby, minlength=180)
        candidates = []
        for _ in range(3):
            color = int(votes.argmax())
            if not votes[color]:
                break
            candidates = [(n, p) for n, p in _patches(before, old, color) if np.linalg.norm(p - anchor) <= _NEAR]
            if len(candidates) == 1:
                break
            if candidates:
                return Motion("unknown (hidden or ambiguous)")
            votes[(color + np.arange(-12, 13)) % 180] = 0
        if not candidates:
            continue
        size, source = candidates[0]
        matches = [p for n, p in _patches(after, new, color)
                   if 0.45 <= n / size <= 2.2 and np.linalg.norm(p - source) <= np.linalg.norm(end - start) + 0.05]
        if len(matches) != 1:
            return Motion("unknown (hidden or ambiguous)", source)
        target = matches[0]
        delta = target - source
        length = np.linalg.norm(delta)
        if length < _STILL:
            trend = "nearly still"
        elif np.linalg.norm(end - start) >= _STILL and np.linalg.norm(delta - (end - start)) <= _FOLLOW_ERROR:
            trend = "similar to hand"
        else:
            trend = "different from hand"
        return Motion(f"~{length * 100:.1f} cm, {trend}", source, target)
    return Motion("unknown (no distinct patch)")
