"""Visual evidence around the gripper in two snapshots.

Only a fixed view with both gripper centres in view supports a pixel difference. Reappearing foreground
is a motion cue, not an object identity: the arm itself can move through the same region.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from zipfile import BadZipFile

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

if TYPE_CHECKING:
    from pathlib import Path

# Metres around the gripper centres to inspect, and the smallest depth change to count.
_MARGIN = 0.07
_DEPTH_CHANGE = 0.01
# A change in any colour channel, above typical JPEG noise.
_RGB_CHANGE = 30
# Maximum disagreement between the two 3-D translations during a lift, in metres.
_LIFT_TOLERANCE = 0.015
# Allow small calibration offsets in the image plane and along the optical axis, in metres.
_SEARCH_RADIUS = 0.01
_HAND_DEPTH_GAP = 0.04
# Panel and annotation colours in RGB.
_BACKGROUND = (19, 32, 48)
_GRIPPER = (64, 232, 224)
_CHANGE = (255, 177, 65)
_FONT = ImageFont.load_default(size=20)


@dataclass(frozen=True, slots=True)
class _Track:
    """Translation of a uniquely matched surface in pixels and camera coordinates (metres)."""

    pixels: tuple[int, int] | None
    translation: np.ndarray | None


def compare_view(
    session_dir: Path, before: dict[str, Any], after: dict[str, Any], start: list[float], end: list[float],
    output: Path | None,
    *, lift: dict[str, Any] | None = None,
) -> str:
    """Compare a fixed view. A lift-only reference comparison leaves the action image untouched."""
    cameras = before["cameras"]
    common = [name for name in cameras if name in after["cameras"]]
    selected = None
    for name in sorted(common, key=lambda n: not (cameras[n]["depth"] and after["cameras"][n]["depth"])):
        first, last = cameras[name], after["cameras"][name]
        if not all(np.allclose(first[k], last[k], atol=1e-5, rtol=0) for k in ("intrinsics", "extrinsics")):
            continue
        # Extrinsics take optical coordinates to the body. Project both centres in the same image plane.
        transform = np.asarray(first["extrinsics"])
        intrinsics = np.asarray(first["intrinsics"])
        local = (np.array([start[:3], end[:3]]) - transform[:3, 3]) @ transform[:3, :3]
        if not np.isfinite(local).all() or local[:, 2].min() <= 0 or min(intrinsics[0, 0], intrinsics[1, 1]) <= 0:
            continue
        projected = local @ intrinsics.T
        pixels = np.rint(projected[:, :2] / local[:, 2:])
        try:
            images = [np.array(Image.open(session_dir / view["image"]).convert("RGB")) for view in (first, last)]
        except OSError:
            continue
        height, width = images[0].shape[:2]
        if images[1].shape != images[0].shape or not ((pixels >= 0) & (pixels < [width, height])).all():
            continue

        margin = np.clip(_MARGIN * intrinsics.diagonal()[:2] / local[:, 2:], 12, max(12, min(width, height) / 3))
        x, y = np.maximum(0, (pixels - margin).min(axis=0)).astype(int)
        right, bottom = np.minimum([width, height], (pixels + margin).max(axis=0) + 1).astype(int)
        area = np.s_[y:bottom, x:right]
        old, new = (image[area] for image in images)
        changed = cv2.absdiff(old, new).max(axis=2) > _RGB_CHANGE
        rgb = f"RGB {changed.mean():.1%} changed"
        depth = "depth unavailable"
        shift = None
        track = None
        a, b = (_depth(session_dir, view["depth"], (height, width)) for view in (first, last))
        if a is not None and b is not None:
            a, b = a[area], b[area]
            valid = np.isfinite(a) & np.isfinite(b) & (a > 0) & (b > 0)
            if valid.any():
                delta = np.subtract(b, a, out=np.zeros_like(a), where=valid)
                depth = f"depth {(np.abs(delta[valid]) > _DEPTH_CHANGE).mean():.1%} of valid"
                track = _track(old, new, delta, a, b, pixels[0].astype(int), (x, y), intrinsics, local[0, 2])
                if track is not None:
                    shift = track.pixels
                    if lift is not None and track.translation is not None:
                        error = float(np.linalg.norm(track.translation - (local[1] - local[0])))
                        lift["residual_cm"] = round(error * 100, 2)
                        lift["status"] = "follows" if error <= _LIFT_TOLERANCE else "possible slip or missed grasp"
                changed |= np.abs(delta) > _DEPTH_CHANGE

        motion = "no visible change" if not changed.any() else "object motion uncertain"
        if shift is not None:
            motion = f"foreground shift ({shift[0]:+d}, {shift[1]:+d}) px"
        travel = float(np.linalg.norm(local[1] - local[0]) * 100)
        caveat = " (may include gripper)" if shift is not None else ""
        # Keep the first usable comparison as a fallback if every fixed camera is occluded.
        reliable = track is not None and (track.translation is not None or (lift is None and shift is not None))
        if selected is None or reliable:
            summary = f"{name} near gripper: {rgb}, {depth}, {motion}{caveat}."
            selected = summary, images, pixels, travel, (x, y), changed, (rgb, depth, motion)
        if reliable:
            break
    if selected is None:
        return "No common fixed view with readable images and both gripper centres in bounds. Object motion unknown."
    summary, images, pixels, travel, origin, changed, labels = selected
    if output is not None:
        _draw(images, (before["tick"], after["tick"]), pixels, travel, origin, changed, labels, output)
    return summary


def _depth(session_dir: Path, path: str | None, shape: tuple[int, int]) -> np.ndarray | None:
    """A missing or damaged depth image still leaves the colour pair usable."""
    if path is None:
        return None
    try:
        with np.load(session_dir / path) as archive:
            depth = archive["depth"]
    except (OSError, KeyError, ValueError, EOFError, BadZipFile):
        return None
    return depth if depth.shape == shape else None


def _seed(
    depth: np.ndarray, cx: int, cy: int, hand_depth: float, focal: float,
) -> tuple[int, int] | None:
    """Recover a small projection error only when a single nearby surface has support at finger depth."""
    level = depth[cy, cx]
    if level > 0 and abs(level - hand_depth) <= _HAND_DEPTH_GAP:
        return cx, cy
    radius = max(2, round(_SEARCH_RADIUS * focal / hand_depth))
    rows, cols = np.ogrid[:depth.shape[0], :depth.shape[1]]
    distance = (rows - cy) ** 2 + (cols - cx) ** 2
    nearby = (distance <= radius ** 2) & (np.abs(depth - hand_depth) <= _HAND_DEPTH_GAP) & (depth > 0)
    _, labels, stats, _ = cv2.connectedComponentsWithStats(nearby.astype(np.uint8))
    candidates = np.flatnonzero(stats[1:, cv2.CC_STAT_AREA] >= 8) + 1
    if len(candidates) == 1:
        y, x = np.unravel_index(np.argmin(np.where(labels == candidates[0], distance, np.inf)), depth.shape)
        return int(x), int(y)
    # A surface behind the fingers may still support a 2-D slide. Never use it as lift evidence.
    if not nearby.any() and np.isfinite(level) and level > hand_depth:
        return cx, cy
    return None


def _track(
    old: np.ndarray, new: np.ndarray, delta: np.ndarray, depth: np.ndarray, last: np.ndarray,
    centre: np.ndarray, origin: tuple[int, int], intrinsics: np.ndarray, hand_depth: float,
) -> _Track | None:
    """Follow the surface at the initial finger centre. A second match makes the identity ambiguous.

    Use the original surface even for a short slide where only a narrow strip has left. A larger moving
    neighbour must never take over if the selected patch stays still or disappears behind a finger.
    """
    cx, cy = centre - origin
    seed = _seed(depth, cx, cy, hand_depth, intrinsics[0, 0])
    if seed is None:
        return None
    cx, cy = seed
    level = depth[cy, cx]
    surface = (np.abs(depth - level) <= _DEPTH_CHANGE).astype(np.uint8)
    _, labels, stats, _ = cv2.connectedComponentsWithStats(surface)
    index = labels[cy, cx]
    moving = labels == index
    # Separate touching objects of different colours without splitting off small texture marks.
    colour = np.abs(old.astype(np.int16) - old[cy, cx]).max(axis=2) <= 60
    if np.count_nonzero(moving & ~colour) >= 64:
        _, parts, boxes, _ = cv2.connectedComponentsWithStats((moving & colour).astype(np.uint8))
        part = parts[cy, cx]
        if boxes[part, cv2.CC_STAT_AREA] >= 64:
            moving = parts == part
            stats, index = boxes, part
    x, y, width, height, size = stats[index]
    if not 64 <= size < 0.8 * depth.size or min(width, height) < 4:
        return None
    x0, y0 = max(0, x - 4), max(0, y - 4)
    patch = old[y0:y + height + 4, x0:x + width + 4]
    if patch.std(axis=(0, 1)).max() < 8:
        return None
    scores = cv2.matchTemplate(new, patch, cv2.TM_CCOEFF_NORMED)
    _, score, _, (u, v) = cv2.minMaxLoc(scores)
    if score < 0.8:
        return None
    # A lookalike in either image can exchange places with the target. Ignore the peak's own neighbourhood.
    rx, ry = max(2, width // 2), max(2, height // 2)
    original = cv2.matchTemplate(old, patch, cv2.TM_CCOEFF_NORMED)
    for response, a, b, best in ((scores, u, v, score), (original, x0, y0, 1.0)):
        response[max(0, b-ry):b+ry+1, max(0, a-rx):a+rx+1] = -1
        if response.max() >= best - 0.05:
            return None
    du, dv = int(u - x0), int(v - y0)
    rows, cols = np.where(moving)
    arrival = delta[rows + dv, cols + du] < -_DEPTH_CHANGE
    _, _, strips, _ = cv2.connectedComponentsWithStats((moving & (delta > _DEPTH_CHANGE)).astype(np.uint8))
    shift = None
    for _, _, w, h, area in strips[1:]:
        if min(w, h) >= 4 and area >= 64 and (du or dv) and arrival.sum() >= 0.5 * area:
            shift = (du, dv)
            break

    # A pure lift along the optical axis can have zero pixel shift. Estimate its depth independently.
    values = last[rows + dv, cols + du]
    values = values[np.isfinite(values) & (values > 0)]
    if len(values) < 0.8 * size or abs(level - hand_depth) > _HAND_DEPTH_GAP:
        return _Track(shift, None)
    z = float(np.median(values))
    if np.count_nonzero(np.abs(values - z) <= _DEPTH_CHANGE) < 0.8 * size:
        return _Track(shift, None)
    if (du or dv) and shift is None:
        return _Track(None, None)
    point = np.array(seed) + origin
    uv = np.array([point, point + (du, dv)])
    rays = (uv - intrinsics[:2, 2]) / intrinsics.diagonal()[:2]
    points = np.column_stack((rays, np.ones(2))) * np.array([[level], [z]])
    return _Track(shift, points[1] - points[0])


def _draw(
    images: list[np.ndarray], ticks: tuple[int, int], pixels: np.ndarray, travel: float, origin: tuple[int, int],
    changed: np.ndarray, labels: tuple[str, str, str], output: Path,
) -> None:
    """The gripper track in cyan, changed regions in amber, and the sampled rectangle in white."""
    height, width = images[0].shape[:2]
    scale = min(640 / width, 560 / height)
    w, h = round(width * scale), round(height * scale)
    band = 48
    panel = max(w, 540)
    canvas = Image.new("RGB", (panel * 2 + 4, h + 2 * band), _BACKGROUND)
    draw = ImageDraw.Draw(canvas)
    p, q = np.rint(pixels * scale).astype(int)
    length = np.linalg.norm(q - p)
    x, y = origin
    corners = np.rint(np.array([(x, y), (x + changed.shape[1] - 1, y + changed.shape[0] - 1)]) * scale).astype(int)
    mask = cv2.morphologyEx(changed.astype(np.uint8), cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE, offset=(int(x), int(y)))
    outlines = [np.rint(c * scale).astype(np.int32) for c in contours if cv2.contourArea(c) >= 16]
    for i, (image, title, tick) in enumerate(zip(images, ("BEFORE", "AFTER"), ticks, strict=True)):
        offset = i * (panel + 4)
        draw.text((offset + 16, 12), title, fill=_GRIPPER, font=_FONT)
        if i:
            draw.text((offset + 120, 12), f"Gripper travel  {travel:.1f} cm", fill=_GRIPPER, font=_FONT)
        draw.text((offset + panel - 16, 12), f"tick {tick}", anchor="ra", fill="white", font=_FONT)
        view = cv2.resize(image, (w, h), interpolation=cv2.INTER_AREA)
        cv2.rectangle(view, corners[0], corners[1], (235, 240, 246), 1, cv2.LINE_AA)
        cv2.drawContours(view, outlines, -1, _CHANGE, 2, cv2.LINE_AA)
        for colour, thickness in ((_BACKGROUND, 5), (_GRIPPER, 2)):
            if i and length > 8:
                cv2.arrowedLine(view, p, q, colour, thickness, cv2.LINE_AA, tipLength=min(0.35, 15 / length))
            cv2.circle(view, q if i else p, 7, colour, thickness, cv2.LINE_AA)
        canvas.paste(Image.fromarray(view), (offset + (panel - w) // 2, band))
    for i, label in enumerate(labels):
        draw.text((16 + i * panel // 2, band + h + 12), label, fill=_CHANGE if i == 2 else "white", font=_FONT)
    canvas.save(output)
