"""Compare the measured grasp points and the surface near them in two published snapshots."""

from __future__ import annotations

import math
from typing import Any
from zipfile import BadZipFile

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from robot.base.protocol.frames import pose_matrix

# Half-width of the patch around the grasp point and margin around the motion, in metres.
_PATCH = 0.035
_MARGIN = 0.10
# Colour of the grasp point before and after, and of the matched patch.
_BEFORE = (255, 186, 45)
_AFTER = (0, 216, 214)
_PATCH_COLOR = (172, 66, 220)


def motion(start: list[float], end: list[float]) -> str:
    """Translation in cm and shortest rotation in degrees, invariant to a quaternion's sign."""
    a, b = pose_matrix(start), pose_matrix(end)
    distance = np.linalg.norm(b[:3, 3] - a[:3, 3]) * 100
    cosine = (np.trace(a[:3, :3].T @ b[:3, :3]) - 1) / 2
    return f"{distance:.2f} cm / {math.degrees(math.acos(np.clip(cosine, -1, 1))):.1f} deg"


def _project(camera: dict[str, Any], pose: list[float]) -> tuple[int, int, float] | None:
    """Pixel and pixels per metre at the grasp point, if in front of the camera."""
    k = np.asarray(camera["intrinsics"], dtype=float)
    transform = np.asarray(camera["extrinsics"], dtype=float)
    if k.shape != (3, 3) or not np.isfinite(k).all() or k[0, 0] <= 0 or k[1, 1] <= 0:
        raise ValueError("invalid camera intrinsics")
    if transform.shape != (4, 4) or not np.isfinite(transform).all():
        raise ValueError("invalid camera extrinsics")
    point = np.linalg.solve(transform, [*pose[:3], 1])
    if point[2] <= 0:
        return None
    u, v, z = k @ point[:3]
    if not np.isfinite([u, v, z]).all() or z <= 0:
        raise ValueError("invalid camera projection")
    return round(float(u / z)), round(float(v / z)), float(k[0, 0] / z)


def _depth(camera: dict[str, Any]) -> np.ndarray | None:
    if camera["depth"] is None:
        return None
    try:
        with np.load(camera["depth"]) as archive:
            return archive["depth"]
    except (OSError, EOFError, BadZipFile, KeyError, ValueError):
        return None


def _changes(
    images: list[np.ndarray], cameras: list[dict[str, Any]], points: list[tuple[int, int, float]]
) -> tuple[str, float | None]:
    """Measure local differences and match the original patch in a fixed camera. Draw only a distinct match."""
    (x, y, scale), (u, v, _) = points
    margin = max(1, round(_MARGIN * scale))
    h, w = images[0].shape[:2]
    left, top = max(0, min(x, u) - margin), max(0, min(y, v) - margin)
    region = np.s_[top:min(h, max(y, v) + margin + 1), left:min(w, max(x, u) + margin + 1)]
    a, b = (image[region] for image in images)
    changed = cv2.absdiff(a, b).max(axis=2) > 30
    rgb_change = f"RGB change {changed.mean():.1%}"
    d1, d2 = map(_depth, cameras)
    depth_change = "depth unavailable"
    if d1 is not None and d2 is not None and d1.shape == d2.shape == (h, w):
        good = np.isfinite(d1) & np.isfinite(d2) & (d1 > 0) & (d2 > 0)
        if good[region].any():
            delta = (d2[region][good[region]] - d1[region][good[region]]) * 100
            depth_change = f"depth change >1 cm in {(np.abs(delta) > 1).mean():.1%} of valid pixels"

    r = round(_PATCH * scale)
    summary = f"{rgb_change}, {depth_change}"
    unknown = f"{summary}, object motion unclear"
    if r < 4 or x - r < 0 or y - r < 0 or x + r >= w or y + r >= h:
        return unknown, None
    patch = images[0][y-r:y+r+1, x-r:x+r+1]
    if patch.std(axis=(0, 1)).max() < 10:
        return unknown, None
    scores = cv2.matchTemplate(b, patch, cv2.TM_CCOEFF_NORMED)
    _, score, _, (i, j) = cv2.minMaxLoc(scores)
    # Reject weak matches and repeated patterns with a comparable peak elsewhere.
    scores[max(0, j-r):j+r+1, max(0, i-r):i+r+1] = -1
    if score < 0.8 or scores.max() > score - 0.05:
        return unknown, None
    px, py = left + i + r, top + j + r
    for image, (cx, cy) in zip(images, ((x, y), (px, py))):
        cv2.rectangle(image, (cx-r, cy-r), (cx+r, cy+r), _PATCH_COLOR, 2)
    shift = math.hypot(px - x, py - y)
    gap = math.hypot(px - u, py - v)
    match = f"patch moved {shift:.1f} px (ends {gap:.1f} px from grasp point)"
    return f"{summary}, {match}", shift


def view(
    cameras: list[dict[str, Any]], poses: list[list[float]], ticks: tuple[int, int], travel: str
) -> tuple[str, Image.Image]:
    """Keep camera motion out of the evidence for object motion."""
    images = []
    for camera in cameras:
        with Image.open(camera["image"]) as source:
            images.append(np.array(source.convert("RGB")))
    # A bad calibration must not discard the arm measurements or terminate the node.
    try:
        points = [_project(camera, pose) for camera, pose in zip(cameras, poses)]
    except (ValueError, np.linalg.LinAlgError):
        points = [None, None]
        evidence = "invalid camera calibration, object motion unclear"
    else:
        evidence = "grasp point outside view, object motion unclear"
    for i, (p, image) in enumerate(zip(points, images)):
        if p is not None and not (0 <= p[0] < image.shape[1] and 0 <= p[1] < image.shape[0]):
            points[i] = None
    visible = [p for p in points if p is not None]
    shift = None
    if len(visible) == 2:
        fixed = images[0].shape == images[1].shape and all(
            np.allclose(cameras[0][key], cameras[1][key], atol=1e-6, rtol=0) for key in ("intrinsics", "extrinsics")
        )
        if not fixed:
            evidence = "camera moved, object motion unclear"
        else:
            evidence, shift = _changes(images, cameras, visible)
            start, end = visible[0][:2], visible[1][:2]
            if math.dist(start, end) > 6:
                cv2.arrowedLine(images[1], start, end, (20, 39, 60), 5, cv2.LINE_AA, tipLength=0.2)
                cv2.arrowedLine(images[1], start, end, _AFTER, 2, cv2.LINE_AA, tipLength=0.2)

    width = max(300, *(image.shape[1] for image in images))
    height = max(image.shape[0] for image in images)
    canvas = Image.new("RGB", (2 * width + 4, height + 72), "#14273c")
    draw = ImageDraw.Draw(canvas)
    font = ImageFont.load_default(size=18)
    for index, (label, color) in enumerate((("BEFORE", _BEFORE), ("AFTER", _AFTER))):
        offset = index * (width + 4)
        draw.text((offset + 12, 8), f"{label}   /   tick {ticks[index]}", color, font=font)
        p = points[index]
        if p is not None:
            cv2.circle(images[index], p[:2], 7, (20, 39, 60), 5, cv2.LINE_AA)
            cv2.circle(images[index], p[:2], 7, color, 3, cv2.LINE_AA)
        canvas.paste(Image.fromarray(images[index]), (offset, 35))
    draw.text((12, height + 43), f"Gripper   {travel}", "white", font=font)
    if shift is not None:
        draw.text((width + 16, height + 43), f"Patch   {shift:.1f} px", "#e2a4ff", font=font)
    return evidence, canvas
