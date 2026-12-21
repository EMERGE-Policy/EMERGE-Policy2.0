"""The annotated before/after image for `action_comparison`.

It puts the fixed camera's before and after views side by side and draws what the numbers say: an arrow between
each arm's projected grasp points, a box around the coarse depth/RGB change, and an arrow between the old and new
depth centroids when one was estimated. The bottom carries the same measured summary as the message. Projection
is only a view over the exact state numbers; a point outside the image or behind the camera is left undrawn.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from emerge.nodes.action_comparison.compare import ArmChange, Comparison

# How large one source image is allowed to be in the composite.
_MAX_PANEL_WIDTH = 640
_MAX_PANEL_HEIGHT = 480
_MIN_CANVAS_WIDTH = 900
_PADDING = 18
_GAP = 18
_BACKGROUND = "#18191d"
_TEXT = "#f2f3f5"
_MUTED = "#aab1bb"
_BEFORE = "#7dd3fc"
_AFTER = "#86efac"
_ARMS = ("#38bdf8", "#fb923c", "#f472b6", "#facc15", "#a78bfa", "#34d399")
_CHANGE = "#86efac"
_FONT_TITLE = ImageFont.load_default(size=23)
_FONT_LABEL = ImageFont.load_default(size=19)
_FONT_TAG = ImageFont.load_default(size=16)
_FONT_BODY = ImageFont.load_default(size=17)


def draw_comparison(
    comparison: Comparison,
    before_observation: Mapping[str, Any],
    after_observation: Mapping[str, Any],
    summary: str,
) -> Image.Image:
    """The annotated before/after composite, or a text card when the two ticks share no fixed camera view."""
    camera = comparison.scene.camera
    before_entry = before_observation["cameras"].get(camera) if camera is not None else None
    after_entry = after_observation["cameras"].get(camera) if camera is not None else None
    fixed = before_entry is not None and after_entry is not None and comparison.scene.kind != "unavailable"
    before_panel = after_panel = None
    before_size = after_size = (0, 0)
    if before_entry is not None and after_entry is not None:
        before_panel, before_size = _read_panel(before_entry["image"])
        after_panel, after_size = _read_panel(after_entry["image"])

    title = (
        f"ACTION COMPARISON | body {comparison.body} | {comparison.requester} | "
        f"tick {comparison.before_tick} -> {comparison.after_tick}"
    )
    body_text = _numbered_summary(summary)
    scratch = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    panel_width = (
        before_panel.width + _GAP + after_panel.width
        if before_panel is not None and after_panel is not None
        else 0
    )
    text_width = max(
        _MIN_CANVAS_WIDTH - 2 * _PADDING,
        panel_width,
        int(scratch.textlength(title, font=_FONT_TITLE)),
    )
    footer_lines = _wrap(body_text, text_width, _FONT_BODY)
    title_lines = _wrap(title, text_width, _FONT_TITLE)
    line_height = 23
    title_line_height = 30
    header_h = len(title_lines) * title_line_height + 10
    band_h = 34
    panel_h = max(before_panel.height, after_panel.height) if before_panel is not None else 0
    footer_top = _PADDING + header_h + (band_h + panel_h + _GAP if before_panel is not None else 0)
    footer_h = len(footer_lines) * line_height
    canvas_w = text_width + 2 * _PADDING
    canvas_h = footer_top + footer_h + _PADDING
    canvas = Image.new("RGB", (canvas_w, canvas_h), _BACKGROUND)
    draw = ImageDraw.Draw(canvas)
    y = _PADDING
    for line in title_lines:
        draw.text((_PADDING, y), line, fill=_TEXT, font=_FONT_TITLE)
        y += title_line_height
    if before_panel is None or after_panel is None:
        footer_top = y + 6
        canvas_h = footer_top + footer_h + _PADDING
        canvas = Image.new("RGB", (canvas_w, canvas_h), _BACKGROUND)
        draw = ImageDraw.Draw(canvas)
        for number, line in enumerate(title_lines):
            draw.text((_PADDING, _PADDING + number * title_line_height), line, fill=_TEXT, font=_FONT_TITLE)
    else:
        y += 6
        left_x = _PADDING
        right_x = _PADDING + before_panel.width + _GAP
        draw.text((left_x, y), f"BEFORE | tick {comparison.before_tick}", fill=_BEFORE, font=_FONT_LABEL)
        draw.text((right_x, y), f"AFTER | tick {comparison.after_tick}", fill=_AFTER, font=_FONT_LABEL)
        y += band_h
        canvas.paste(before_panel, (left_x, y))
        canvas.paste(after_panel, (right_x, y))
        draw = ImageDraw.Draw(canvas)
        before_box = (left_x, y, left_x + before_panel.width, y + before_panel.height)
        after_box = (right_x, y, right_x + after_panel.width, y + after_panel.height)
        for number, arm in enumerate(comparison.arms, start=1):
            color = _ARMS[(number - 1) % len(_ARMS)]
            _draw_arm(
                draw, number, arm, color, before_entry, after_entry, before_size, after_size,
                before_box, after_box, fixed,
            )
        _draw_scene(draw, comparison, after_entry, after_size, after_box, fixed)
    y = footer_top
    for line in footer_lines:
        draw.text((_PADDING, y), line, fill=_TEXT, font=_FONT_BODY)
        y += line_height
    return canvas


def _read_panel(path: str) -> tuple[Image.Image, tuple[int, int]]:
    with Image.open(path) as opened:
        image = opened.convert("RGB")
    width, height = image.size
    scale = min(1.0, _MAX_PANEL_WIDTH / width, _MAX_PANEL_HEIGHT / height)
    if scale < 1.0:
        image = image.resize((round(width * scale), round(height * scale)), Image.Resampling.LANCZOS)
    return image, (width, height)


def _draw_arm(
    draw: ImageDraw.ImageDraw,
    number: int,
    arm: ArmChange,
    color: str,
    before_entry: Mapping[str, Any],
    after_entry: Mapping[str, Any],
    before_size: tuple[int, int],
    after_size: tuple[int, int],
    before_box: tuple[int, int, int, int],
    after_box: tuple[int, int, int, int],
    fixed: bool,
) -> None:
    start_on_before = _project(arm.before_pose[:3], before_entry, before_size)
    if start_on_before is not None:
        point = _panel_point(start_on_before, before_box, before_size)
        _dot(draw, point, color)
        _badge(draw, _inside((point[0] + 15, point[1] - 3), before_box), str(number), color, before_box)
    after_point = _project(arm.after_pose[:3], after_entry, after_size)
    if after_point is None:
        return
    end = _panel_point(after_point, after_box, after_size)
    start = _project(arm.before_pose[:3], after_entry, after_size) if fixed else None
    if fixed and start is not None:
        origin = _panel_point(start, after_box, after_size)
        if math.dist(origin, end) >= 3:
            _arrow(draw, origin, end, color)
            _dot(draw, origin, color, radius=4, filled=False)
        else:
            _dot(draw, end, color)
    else:
        _dot(draw, end, color)
    _badge(draw, _inside((end[0] + 15, end[1] + 12), after_box), str(number), color, after_box)


def _draw_scene(
    draw: ImageDraw.ImageDraw,
    comparison: Comparison,
    after_entry: Mapping[str, Any],
    after_size: tuple[int, int],
    after_box: tuple[int, int, int, int],
    fixed: bool,
) -> None:
    scene = comparison.scene
    if scene.kind == "unavailable" or scene.box is None:
        return
    left, top, right, bottom = scene.box
    scale_x = (after_box[2] - after_box[0]) / after_size[0]
    scale_y = (after_box[3] - after_box[1]) / after_size[1]
    box = (
        round(after_box[0] + left * scale_x),
        round(after_box[1] + top * scale_y),
        round(after_box[0] + right * scale_x),
        round(after_box[1] + bottom * scale_y),
    )
    draw.rectangle(box, outline=_CHANGE, width=3)
    _tag(draw, (box[0] + 4, max(after_box[1] + 4, box[1] - 25)), "[S] changed region", _CHANGE, after_box)
    if not fixed or scene.old_point is None or scene.new_point is None:
        return
    old = _project(scene.old_point, after_entry, after_size)
    new = _project(scene.new_point, after_entry, after_size)
    if old is None or new is None:
        return
    origin = _panel_point(old, after_box, after_size)
    end = _panel_point(new, after_box, after_size)
    if math.dist(origin, end) >= 3:
        _arrow(draw, origin, end, _CHANGE)
        _badge(draw, _inside((end[0] + 13, end[1] - 12), after_box), "S", _CHANGE, after_box)


def _project(point: Sequence[float], camera: Mapping[str, Any], size: tuple[int, int]) -> tuple[float, float] | None:
    extrinsics = np.asarray(camera["extrinsics"], dtype=float)
    intrinsics = np.asarray(camera["intrinsics"], dtype=float)
    to_camera = np.linalg.inv(extrinsics)
    camera_point = to_camera[:3, :3] @ np.asarray(point, dtype=float) + to_camera[:3, 3]
    if camera_point[2] <= 1e-6:
        return None
    column = intrinsics[0, 0] * camera_point[0] / camera_point[2] + intrinsics[0, 2]
    row = intrinsics[1, 1] * camera_point[1] / camera_point[2] + intrinsics[1, 2]
    if not (0 <= column < size[0] and 0 <= row < size[1]):
        return None
    return float(column), float(row)


def _panel_point(point: tuple[float, float], box: tuple[int, int, int, int], source: tuple[int, int]) -> tuple[int, int]:
    x = box[0] + point[0] * (box[2] - box[0]) / source[0]
    y = box[1] + point[1] * (box[3] - box[1]) / source[1]
    return round(x), round(y)


def _dot(
    draw: ImageDraw.ImageDraw, point: tuple[int, int], color: str, radius: int = 6, filled: bool = True
) -> None:
    bounds = (point[0] - radius, point[1] - radius, point[0] + radius, point[1] + radius)
    draw.ellipse(bounds, fill=color if filled else _BACKGROUND, outline=color, width=3)


def _badge(
    draw: ImageDraw.ImageDraw,
    point: tuple[int, int],
    text: str,
    color: str,
    within: tuple[int, int, int, int],
) -> None:
    radius = 11
    x, y = _inside(point, within, margin=radius)
    draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill="#0b0c0e", outline=color, width=3)
    left, top, right, bottom = draw.textbbox((0, 0), text, font=_FONT_TAG)
    draw.text((x - (right - left) / 2, y - (bottom - top) / 2 - top), text, fill=color, font=_FONT_TAG)


def _inside(
    point: tuple[int, int], within: tuple[int, int, int, int], margin: int = 4
) -> tuple[int, int]:
    return (
        min(max(point[0], within[0] + margin), within[2] - margin),
        min(max(point[1], within[1] + margin), within[3] - margin),
    )


def _arrow(draw: ImageDraw.ImageDraw, start: tuple[int, int], end: tuple[int, int], color: str) -> None:
    draw.line([start, end], fill="#0b0c0e", width=6)
    draw.line([start, end], fill=color, width=3)
    angle = math.atan2(end[1] - start[1], end[0] - start[0])
    size = 13
    first = (end[0] - size * math.cos(angle - 0.45), end[1] - size * math.sin(angle - 0.45))
    second = (end[0] - size * math.cos(angle + 0.45), end[1] - size * math.sin(angle + 0.45))
    draw.polygon([end, first, second], fill=color)


def _tag(
    draw: ImageDraw.ImageDraw,
    at: tuple[int, int],
    text: str,
    color: str,
    within: tuple[int, int, int, int],
) -> None:
    left, top, right, bottom = draw.textbbox((0, 0), text, font=_FONT_TAG)
    width, height = right - left, bottom - top
    x = min(max(at[0], within[0] + 4), max(within[0] + 4, within[2] - width - 8))
    y = min(max(at[1], within[1] + 4), max(within[1] + 4, within[3] - height - 8))
    draw.rounded_rectangle((x - 3, y - 2, x + width + 4, y + height + 3), radius=3, fill="#0b0c0e")
    draw.text((x, y), text, fill=color, font=_FONT_TAG)


def _wrap(text: str, width: int, font: ImageFont.FreeTypeFont) -> list[str]:
    draw = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    lines: list[str] = []
    for paragraph in text.splitlines():
        words = paragraph.split()
        if not words:
            lines.append("")
            continue
        line = words[0]
        for word in words[1:]:
            candidate = f"{line} {word}"
            if draw.textlength(candidate, font=font) <= width:
                line = candidate
            else:
                lines.append(line)
                line = word
        lines.append(line)
    return lines


def _numbered_summary(summary: str) -> str:
    lines = summary.splitlines()[1:]
    numbered: list[str] = []
    arm_number = 0
    for line in lines:
        if line.startswith("- "):
            arm_number += 1
            line = f"[{arm_number}] {line[2:]}"
        elif line.startswith("Scene/object"):
            line = f"[S] {line}"
        numbered.append(line)
    return "\n".join(numbered)
