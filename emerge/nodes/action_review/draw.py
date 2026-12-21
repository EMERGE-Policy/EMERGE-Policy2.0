# -*- coding: utf-8 -*-
"""Draws an action review on the camera image of the snapshot after the action.

The image is the after frame. Pixels whose depths or colours changed near the gripper are tinted soft amber and their
largest patches boxed. Each arm's end-effector motion is an arrow from where it was to where it is, the before
position is a muted blue dot and a commanded pose is marked in muted purple. A dark legend in the top-left carries the
numbers: tick numbers, each arm's distance and turn, gripper reading and target error, and the rough scene
change. Text is Latin only, as in the shared image tool, because the built-in font has no Chinese glyphs.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from emerge.nodes.action_review.compare import ArmReview, VisualChange, project_point
from emerge.tools_library.images import FONT_SIZE, Annotation, draw_annotation

# Changed pixels are tinted this soft amber over the after image, with this opacity.
_TINT = np.array([245, 210, 90], dtype=np.float32)
_TINT_ALPHA = 0.30
# Muted colours for the marks, so the review reads like a measured annotation rather than a warning screen.
_BEFORE_COLOR = "#2f6f9a"
_MOTION_COLOR = "#2c7a4b"
_COMMAND_COLOR = "#7b4f8e"
_CHANGE_COLOR = "#a47b18"
# The legend's font, line spacing and padding, in image pixels.
_FONT = ImageFont.load_default(size=FONT_SIZE)
_LINE_HEIGHT = FONT_SIZE + 4
_LEGEND_PADDING = 8
_BACKGROUND = (24, 24, 24)
_BORDER = (120, 120, 120)


def draw_review(
    image_path: Path | str,
    before_camera: Mapping[str, Any],
    after_camera: Mapping[str, Any],
    arms: Sequence[ArmReview],
    visual: VisualChange | None,
    before_tick: int,
    after_tick: int,
) -> Image.Image:
    """The after image with changed pixels tinted, gripper motions arrowed and a numeric legend."""
    with Image.open(image_path) as source:
        opened = source.convert("RGB")
    if visual is not None and visual.mask is not None and visual.mask.shape == (opened.height, opened.width):
        pixels = np.asarray(opened, dtype=np.float32).copy()
        pixels[visual.mask] = pixels[visual.mask] * (1.0 - _TINT_ALPHA) + _TINT * _TINT_ALPHA
        opened = Image.fromarray(pixels.astype(np.uint8))
    width, height = opened.size
    draw = ImageDraw.Draw(opened)
    shapes: list[Annotation] = []
    for arm in arms:
        before_px = project_point(arm.before_pose[:3], before_camera)
        after_px = project_point(arm.after_pose[:3], after_camera)
        before_in = before_px is not None and _inside(before_px, width, height)
        after_in = after_px is not None and _inside(after_px, width, height)
        if before_in:
            shapes.append(Annotation(kind="point", points=[list(before_px)], color=_BEFORE_COLOR))
        if before_in and after_in and math.dist(before_px, after_px) >= 2.0:
            shapes.append(Annotation(kind="arrow", points=[list(before_px), list(after_px)], color=_MOTION_COLOR))
        elif after_in:
            shapes.append(Annotation(kind="point", points=[list(after_px)], color=_MOTION_COLOR))
        if arm.target_pose is not None and after_in:
            target_px = project_point(arm.target_pose[:3], after_camera)
            if target_px is not None and _inside(target_px, width, height):
                if math.dist(after_px, target_px) >= 2.0:
                    shapes.append(Annotation(
                        kind="arrow", points=[list(after_px), list(target_px)], color=_COMMAND_COLOR,
                    ))
                else:
                    shapes.append(Annotation(kind="point", points=[list(target_px)], color=_COMMAND_COLOR))
    if visual is not None:
        for region in visual.regions:
            box = [[float(region.left), float(region.top)], [float(region.right), float(region.bottom)]]
            shapes.append(Annotation(kind="box", points=box, color=_CHANGE_COLOR))
    for shape in shapes:
        draw_annotation(draw, shape, [(float(x), float(y)) for x, y in shape.points])
    lines = _legend_lines(arms, visual, before_tick, after_tick)
    box = draw.multiline_textbbox((0, 0), "\n".join(lines), font=_FONT, spacing=4, stroke_width=2)
    left = 10
    top = 10
    right = min(width - 10, left + (box[2] - box[0]) + 2 * _LEGEND_PADDING)
    bottom = min(height - 10, top + len(lines) * _LINE_HEIGHT + 2 * _LEGEND_PADDING)
    draw.rounded_rectangle((left, top, right, bottom), radius=6, fill=_BACKGROUND, outline=_BORDER, width=1)
    for index, line in enumerate(lines):
        annotation = Annotation(
            kind="text",
            points=[[float(left + _LEGEND_PADDING), float(top + _LEGEND_PADDING + index * _LINE_HEIGHT)]],
            text=line,
            color="white",
        )
        draw_annotation(draw, annotation, [(float(x), float(y)) for x, y in annotation.points])
    return opened


def _legend_lines(
    arms: Sequence[ArmReview], visual: VisualChange | None, before_tick: int, after_tick: int
) -> list[str]:
    lines = [f"Action review: tick {before_tick} -> {after_tick}"]
    for arm in arms:
        line = f"- {arm.arm}: {arm.moved_cm:.1f} cm, {arm.rotated_deg:.1f} deg"
        if arm.gripper is not None:
            line += f"; grip {arm.gripper.after:.2f}"
            if arm.gripper.holding is True:
                line += " (held)"
            elif arm.gripper.holding is False:
                line += " (empty)"
        if arm.target_position_error_cm is not None and arm.target_rotation_error_deg is not None:
            line += (
                f"; target err {arm.target_position_error_cm:.1f} cm / "
                f"{arm.target_rotation_error_deg:.1f} deg"
            )
        lines.append(line)
    if visual is None:
        lines.append("scene change: not checked (no camera)")
    elif visual.changed_pixels == 0:
        lines.append("scene change: none near the gripper")
    else:
        lines.append(f"scene change: {visual.changed_pixels} px in {len(visual.regions)} box(es) (boxed)")
        if visual.median_depth_change_cm is not None and visual.median_abs_depth_change_cm is not None:
            lines.append(
                f"depth shift: median {visual.median_depth_change_cm:+.1f} cm, "
                f"median |shift| {visual.median_abs_depth_change_cm:.1f} cm"
            )
    return lines


def _inside(point: tuple[float, float], width: int, height: int) -> bool:
    return 0.0 <= point[0] < width and 0.0 <= point[1] < height
