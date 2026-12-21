"""Visual evidence around the gripper in two snapshots.

Only a fixed view with both gripper centres in view supports a pixel difference. Reappearing foreground
is a motion cue, not an object identity: the arm itself can move through the same region.
"""

from __future__ import annotations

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
# Panel and annotation colours in RGB.
_BACKGROUND = (19, 32, 48)
_GRIPPER = (64, 232, 224)
_CHANGE = (255, 177, 65)
_FONT = ImageFont.load_default(size=20)


def compare_view(
    session_dir: Path, before: dict[str, Any], after: dict[str, Any], start: list[float], end: list[float], output: Path
) -> str:
    """Summarise local changes and save an annotated pair to `output` when a common fixed view is available."""
    cameras = before["cameras"]
    common = [name for name in cameras if name in after["cameras"]]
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
        a, b = (_depth(session_dir, view["depth"], (height, width)) for view in (first, last))
        if a is not None and b is not None:
            a, b = a[area], b[area]
            valid = np.isfinite(a) & np.isfinite(b) & (a > 0) & (b > 0)
            if valid.any():
                delta = np.subtract(b, a, out=np.zeros_like(a), where=valid)
                depth = f"depth {(np.abs(delta[valid]) > _DEPTH_CHANGE).mean():.1%} of valid"
                shift = _shift(old, new, delta, a)
                changed |= np.abs(delta) > _DEPTH_CHANGE

        motion = "no visible change" if not changed.any() else "object motion uncertain"
        if shift is not None:
            motion = f"foreground shift ({shift[0]:+d}, {shift[1]:+d}) px"
        travel = float(np.linalg.norm(local[1] - local[0]) * 100)
        _draw(images, (before["tick"], after["tick"]), pixels, travel, (x, y), changed, (rgb, depth, motion), output)
        caveat = " (may include gripper)" if shift is not None else ""
        return f"{name} near gripper: {rgb}, {depth}, {motion}{caveat}."
    return "No common fixed view with readable images and both gripper centres in bounds. Object motion unknown."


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


def _shift(old: np.ndarray, new: np.ndarray, delta: np.ndarray, depth: np.ndarray) -> tuple[int, int] | None:
    """Image displacement of a patch that left and appeared closer than the old background elsewhere.

    Comparing centroids of the two change masks would overestimate short moves when the silhouettes overlap.
    Grow the departing strip to include the connected surface at its old depth. Match that patch including
    its edge, and require a new foreground region at the destination.
    """
    left = (delta > _DEPTH_CHANGE).astype(np.uint8)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(left)
    if count < 2:
        return None
    index = 1 + stats[1:, cv2.CC_STAT_AREA].argmax()
    x, y, width, height, size = stats[index]
    if size < 64 or min(width, height) < 4:
        return None
    # For short slides, the destination of the departing strip alone is still inside the old silhouette.
    moving = labels == index
    level = np.median(depth[moving])
    surface = (np.abs(depth - level) <= _DEPTH_CHANGE).astype(np.uint8)
    _, regions, boxes, _ = cv2.connectedComponentsWithStats(surface)
    region = np.bincount(regions[moving]).argmax()
    if region and boxes[region, cv2.CC_STAT_AREA] < 0.8 * depth.size:
        x, y, width, height, _ = boxes[region]
        moving = regions == region
    x0, y0 = max(0, x - 4), max(0, y - 4)
    patch = old[y0:y + height + 4, x0:x + width + 4]
    if patch.std(axis=(0, 1)).max() < 8:
        return None
    scores = cv2.matchTemplate(new, patch, cv2.TM_CCOEFF_NORMED)
    _, score, _, (u, v) = cv2.minMaxLoc(scores)
    du, dv = int(u - x0), int(v - y0)
    if score < 0.8 or (du == 0 and dv == 0):
        return None
    rows, cols = np.where(moving)
    if np.count_nonzero(delta[rows + dv, cols + du] < -_DEPTH_CHANGE) < 0.5 * size:
        return None
    return du, dv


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
