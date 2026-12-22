"""Annotate a pair of camera images without changing the original snapshots."""

from __future__ import annotations

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .comparison import Comparison


def render(change: Comparison) -> Image.Image:
    """Draw the original target and its estimated translation on the same pixel scale."""
    canvas = Image.new("RGB", (1104, 610), "#101e30")
    draw = ImageDraw.Draw(canvas)
    small = ImageFont.load_default(size=16)
    large = ImageFont.load_default(size=24)
    mint, gold, white = "#69efd3", "#ffd073", "#f1f6ff"
    draw.text((24, 19), "Arm motion   /   Snapshot comparison", font=large, fill=white)
    left, top, right, bottom = change.box
    for i, snapshot in enumerate((change.before, change.after)):
        x = 24 + i * 536
        color = gold if i else mint
        label = "AFTER" if i else "BEFORE"
        draw.text((x, 64), f"{label}    /    TICK {snapshot.tick}", font=small, fill=color)
        image = Image.fromarray(snapshot.rgb)
        scale = min(520 / image.width, 312 / image.height)
        size = round(image.width * scale), round(image.height * scale)
        panel = np.array(image.resize(size))
        offset = change.shift_px if i else (0, 0)
        if offset is not None:
            dx, dy = offset
            ink = (255, 208, 115) if i else (105, 239, 211)
            cv2.rectangle(panel, (round((left + dx) * scale), round((top + dy) * scale)),
                          (round((right + dx) * scale) - 1, round((bottom + dy) * scale) - 1), ink, 2)
            if dx or dy:
                u, v = (left + right) / 2, (top + bottom) / 2
                cv2.arrowedLine(panel, (round(u * scale), round(v * scale)),
                                (round((u + dx) * scale), round((v + dy) * scale)), ink, 3, cv2.LINE_AA)
        canvas.paste(Image.fromarray(panel), (x + (520 - size[0]) // 2, 92 + (312 - size[1]) // 2))
    draw.line((24, 420, 1080, 420), fill="#3a5067")
    dx, dy, dz = change.delta_cm
    shift = "Uncertain" if change.shift_px is None else "%+d, %+d px" % change.shift_px
    if change.rgb_changed is None:
        shift = "View changed"
    metrics = [
        ("TRAVEL", f"{change.distance_cm:.2f} cm"),
        ("ROTATION", f"{change.rotation_deg:.1f} deg"),
        ("OPENING", f"{change.before.gripper:.0%} to {change.after.gripper:.0%}"),
        ("PATCH SHIFT   /   X, Y", shift),
    ]
    for i, (name, value) in enumerate(metrics):
        x = 24 + i * 268
        draw.text((x, 440), name, fill=mint, font=small)
        draw.text((x, 466), value, fill=white, font=large)
    draw.text((24, 516), f"Body XYZ   /   {dx:+.2f}, {dy:+.2f}, {dz:+.2f} cm", font=small, fill=white)
    rgb = "n/a" if change.rgb_changed is None else f"{change.rgb_changed:.1%}"
    depth = "n/a" if change.depth_changed is None else f"{change.depth_changed:.1%}"
    draw.text((560, 516), f"Original patch   /   RGB {rgb} changed    Depth {depth} changed", font=small, fill=white)
    draw.text((24, 546), change.goal_error, fill=gold, font=small)
    draw.text((24, 578), "Patch motion is estimated in pixels. Gripper opening alone cannot confirm a grasp.",
              fill="#a7bed4", font=small)
    return canvas
