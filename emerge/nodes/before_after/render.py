"""A two-tick comparison plate. Blue is measured, amber is a local image estimate.

An arrow on the second view starts at the corresponding point in the first. When cameras move,
only the individual grasp centres can be drawn in their own images.
"""

from __future__ import annotations

import math

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from emerge.nodes.before_after.motion import Motion
from emerge.nodes.before_after.vision import Evidence, View

_BLUE = "#56d6ff"
_AMBER = "#ffbd55"
_INK = "#112238"
_WHITE = "#ffffff"


def _mark(
    draw: ImageDraw.ImageDraw, start: np.ndarray, end: np.ndarray, colour: str
) -> None:
    """Draw in plate coordinates, leaving a ring when the two projections coincide."""
    direction = end - start
    length = np.linalg.norm(direction)
    if length > 12:
        angle = math.atan2(direction[1], direction[0])
        tips = [end - 12 * np.asarray([math.cos(a), math.sin(a)]) for a in (angle - 0.56, angle + 0.56)]
        for ink, width in ((_INK, 7), (colour, 3)):
            draw.line([tuple(start), tuple(end)], fill=ink, width=width)
            draw.line([tuple(tips[0]), tuple(end), tuple(tips[1])], fill=ink, width=width, joint="curve")
    for radius, ink in ((8, _INK), (6, colour)):
        draw.ellipse((*(start - radius), *(start + radius)), outline=ink, width=3)


def plate(
    views: tuple[View, View], ticks: tuple[int, int], camera: str, fixed: bool,
    motion: Motion, evidence: Evidence, points: tuple[np.ndarray, np.ndarray] | None,
) -> Image.Image:
    """Annotate the two original views without stretching them or inventing depth."""
    width = 560
    height = round(width * views[0].rgb.shape[0] / views[0].rgb.shape[1])
    canvas = Image.new("RGB", (width * 2 + 4, height + 132), _INK)
    draw = ImageDraw.Draw(canvas)
    title, label = ImageFont.load_default(size=21), ImageFont.load_default(size=17)
    for i, (frame, tick) in enumerate(zip(views, ticks)):
        x = i * (width + 4)
        draw.text((x + 18, 13), f"{('BEFORE', 'AFTER')[i]}    /    TICK {tick}", font=title, fill=_WHITE)
        draw.text((x + width - 18, 25), camera, font=label, fill="#a9bfd6", anchor="rm")
        image = Image.fromarray(frame.rgb).resize((width, height), Image.Resampling.LANCZOS)
        ink = ImageDraw.Draw(image)
        scale = width / frame.rgb.shape[1]
        if frame.pixel is not None:
            start = views[0].pixel if fixed and views[0].pixel is not None else frame.pixel
            _mark(ink, np.asarray(start) * scale, np.asarray(frame.pixel) * scale, _BLUE)
        if points is not None:
            _mark(ink, points[0] * scale, points[i] * scale, _AMBER)
        canvas.paste(image, (x, 50))
    y = height + 62
    draw.text((18, y), f"Gripper    {motion.distance_cm:.2f} cm   /   {motion.angle_deg:.1f} deg",
              font=title, fill=_BLUE)
    change = f"{motion.opening_before:.3f}  >  {motion.opening_after:.3f}"
    draw.text((18, y + 32), f"Opening    {change}    /    {motion.close.replace('_', ' ')}", font=label, fill=_WHITE)
    distance = "unknown" if evidence.distance_cm is None else f"~{evidence.distance_cm:.2f} cm"
    draw.text((width + 22, y), f"Local surface    {distance}    /    {evidence.state.replace('_', '-')}",
              font=title, fill=_AMBER)
    draw.text((width + 22, y + 32), f"{evidence.reason}    /    {evidence.inliers} of {evidence.matches} inliers",
              font=label, fill=_WHITE)
    return canvas
