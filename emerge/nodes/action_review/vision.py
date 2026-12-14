"""Visual evidence for one action, from the two observations matching its measured states.

Compare only like views. The grasp point projects into each image; the region around the two projections
stands in for the unnamed target. A foreground shift is a rough match of surfaces, not an object identity
or a grasp verdict. Read the robot's files through the paths given by `RobotClient`; leave them unchanged.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from zipfile import BadZipFile

import numpy as np
from PIL import Image, ImageDraw, ImageFont

if TYPE_CHECKING:
    from robot import RobotClient

# Radius around either grasp point, and the core left out around both to reduce finger motion, metres.
_RADIUS = 0.14
_CORE = 0.025
# Per-channel intensity and depth (metres) changes large enough to count.
_RGB = 32
_DEPTH = 0.01
# Minimum support in pixels for either side of a match.
_SUPPORT = 12
# Projected end effector and estimated foreground shift, respectively.
_EE = "#46DAFF"
_SURFACE = "#FFC355"


def compare_views(
    robot: RobotClient, arm: str, before: dict[str, Any], after: dict[str, Any], caption: str
) -> tuple[str, Image.Image | None]:
    """A visual note and a labelled pair of images. Prefer a stationary camera with depth and both poses in view.
    Use RGB alone if depth is missing, and withhold pixel differences altogether for a moving camera.
    """
    ticks = before["tick"], after["tick"]
    first, last = (robot.read_observation(tick) for tick in ticks)
    if first is None or last is None:
        return "No paired observations.", None
    cameras = first["cameras"], last["cameras"]
    views = []
    for name in cameras[0].keys() & cameras[1].keys():
        a, b = (entries[name] for entries in cameras)
        fixed = all(np.allclose(a[key], b[key], atol=1e-6, rtol=0) for key in ("intrinsics", "extrinsics"))
        views.append((not fixed, not (a["depth"] and b["depth"]), name))

    fallback = None
    for moving, _, name in sorted(views):
        a, b = (entries[name] for entries in cameras)
        try:
            images = []
            for camera in (a, b):
                with Image.open(camera["image"]) as source:
                    images.append(source.convert("RGB"))
        except OSError:
            continue
        if images[0].size != images[1].size:
            continue
        if fallback is None:
            reason = "camera geometry changed" if moving else "grasp point outside view"
            fallback = name, images, f"No local estimate ({reason})."
        if moving:
            continue

        # Extrinsics map camera to body. Invert the rigid transform for the two measured positions.
        xyz = np.array([state["arms"][arm]["ee_pose"][:3] for state in (before, after)])
        transform = np.asarray(a["extrinsics"])
        points = (xyz - transform[:3, 3]) @ transform[:3, :3]
        if (points[:, 2] <= 0).any():
            continue
        intrinsics = np.asarray(a["intrinsics"])
        pixels = (points @ intrinsics.T)[:, :2] / points[:, 2:]
        width, height = images[0].size
        if not ((pixels >= 0) & (pixels < [width, height])).all():
            continue
        y, x = np.ogrid[:height, :width]
        fx, fy = intrinsics[0, 0], intrinsics[1, 1]
        distance = np.minimum.reduce([
            np.hypot((x - u) / fx, (y - v) / fy) * z for (u, v), z in zip(pixels, points[:, 2])
        ])
        region = (distance >= _CORE) & (distance <= _RADIUS)
        note, shift = _changes(images, region, a["depth"], b["depth"])
        for image, (u, v), z in zip(images, pixels, points[:, 2]):
            rx, ry = _RADIUS * fx / z, _RADIUS * fy / z
            draw = ImageDraw.Draw(image, "RGBA")
            draw.ellipse((u - rx, v - ry, u + rx, v + ry), outline=(17, 35, 55, 130), width=3)
            draw.ellipse((u - rx, v - ry, u + rx, v + ry), outline=_EE)
        _mark(images, pixels, _EE)
        if shift is not None:
            _mark(images, shift, _SURFACE)
        dx, dy = pixels[1] - pixels[0]
        note = f"EE ({dx:+.0f}, {dy:+.0f}) px. {note}"
        return f"{name}: {note}", _pair(images, ticks, name, caption, note, shift is not None)
    if fallback is None:
        return "No matching camera images.", None
    name, images, note = fallback
    return f"{name}: {note}", _pair(images, ticks, name, caption, note, False)


def _changes(
    images: list[Image.Image], region: np.ndarray, first: str | None, last: str | None
) -> tuple[str, np.ndarray | None]:
    """Fractions of the region that changed and, if supported, two foreground centres in image pixels."""
    if region.sum() < _SUPPORT:
        return "Too little area around the gripper.", None
    a, b = (np.asarray(image)[region].astype(np.int16) for image in images)
    rgb = np.abs(a - b).max(axis=1) >= _RGB
    note = f"Local RGB change {rgb.mean():.1%}"
    depths = []
    for path in (first, last):
        if path is None:
            return f"{note}, no paired depth.", None
        try:
            with np.load(path) as archive:
                depth = archive["depth"]
        except (OSError, ValueError, KeyError, BadZipFile, EOFError):
            return f"{note}, unreadable depth.", None
        if depth.shape != region.shape:
            return f"{note}, depth size mismatch.", None
        depths.append(depth[region])
    old, new = depths
    valid = np.isfinite(old) & np.isfinite(new) & (old > 0) & (new > 0)
    if valid.sum() < _SUPPORT or valid.mean() < 0.25:
        return f"{note}, insufficient valid depth.", None
    delta = np.subtract(new, old, where=valid, out=np.zeros_like(old))
    changed = np.abs(delta) >= _DEPTH
    note += f", depth change {changed.sum() / valid.sum():.1%}."
    lost, gained = rgb & (delta >= _DEPTH), rgb & (delta <= -_DEPTH)
    if (lost | gained).sum() < _SUPPORT:
        return f"{note} Few pixels changed in both.", None
    if min(lost.sum(), gained.sum()) < max(_SUPPORT, 0.5 * max(lost.sum(), gained.sum())):
        return f"{note} Shift uncertain.", None

    # Recover overlapping parts as well. The centres of the two changed strips alone exaggerate small shifts.
    colors = np.median(a[lost], axis=0), np.median(b[gained], axis=0)
    if np.abs(colors[0] - colors[1]).max() > _RGB:
        return f"{note} Shift uncertain.", None
    y, x = np.nonzero(region)
    centers = []
    for color, sample, depth, support in zip(colors, (a, b), depths, (lost, gained)):
        match = (np.abs(sample - color).max(axis=1) <= _RGB) & valid
        match &= np.abs(depth - np.median(depth[support])) <= _DEPTH
        if match.sum() < _SUPPORT or match.mean() > 0.5:
            return f"{note} Shift uncertain.", None
        centers.append([x[match].mean(), y[match].mean()])
    shift = np.array(centers)
    dx, dy = shift[1] - shift[0]
    return f"{note} Foreground ~({dx:+.0f}, {dy:+.0f}) px.", shift


def _mark(images: list[Image.Image], points: np.ndarray, color: str) -> None:
    """Mark both centres, drawing an arrow on the second image only for a visible shift."""
    for image, (u, v) in zip(images, points):
        ImageDraw.Draw(image).ellipse((u - 5, v - 5, u + 5, v + 5), color, "black", 1)
    start, end = points
    length = np.linalg.norm(end - start)
    if length < 6:
        return
    along = (end - start) / length * min(14, length * 0.6)
    side = np.array([-along[1], along[0]]) / 2
    draw = ImageDraw.Draw(images[1])
    draw.line([tuple(start), tuple(end)], "black", 5)
    draw.line([tuple(start), tuple(end)], color, 3)
    draw.polygon([tuple(end), tuple(end - along + side), tuple(end - along - side)], color)


def _pair(
    images: list[Image.Image], ticks: tuple[int, int], camera: str, caption: str, note: str, foreground: bool
) -> Image.Image:
    """One side-by-side image with the measurements outside the camera views."""
    width, height = images[0].size
    panel = max(320, width)
    size = min(22, panel // 28)
    font = ImageFont.load_default(size=size)
    lines = []
    for text in (caption, note):
        line = ""
        for word in text.split():
            if line and font.getlength(f"{line} {word}") > 2 * panel - 40:
                lines.append(line)
                line = ""
            line = f"{line} {word}".strip()
        lines.append(line)
    result = Image.new("RGB", (2 * panel + 4, height + (len(lines) + 2) * (size + 9)), "#112337")
    draw = ImageDraw.Draw(result)
    for i, (image, tick, label) in enumerate(zip(images, ticks, ("BEFORE", "AFTER"))):
        x = i * (panel + 4)
        result.paste(image, (x + (panel - width) // 2, size + 16))
        heading = f"{label}    tick {tick}    {camera}"
        draw.text((x + 14, 7), heading, font=font, fill="white")
        if foreground and draw.textlength(heading + "EE    Foreground", font) < panel - 40:
            right = x + panel - 14
            draw.text((right - draw.textlength("    Foreground", font), 7), "EE", font=font, fill=_EE, anchor="ra")
            draw.text((right, 7), "Foreground", font=font, fill=_SURFACE, anchor="ra")
    for i, line in enumerate(lines):
        draw.text((14, height + size + 23 + i * (size + 9)), line, font=font, fill="white")
    return result
