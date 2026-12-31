"""Image operations on the conversation's images: cropping, zooming, annotating, and putting images side by side.

`image_process` only moves and draws pixels: it changes no image it reads and finds nothing in one. Where to crop
and what to draw come from the caller, read off an image it has seen or worked out from a camera's calibration.
One call makes one new PNG from panels, each one source image, done in a fixed order:

    crop        cut the source to a box of its pixels
    scale       resize what is left by a factor; above 1 zooms in
    annotate    draw points, boxes, lines, arrows and text, placed in the source's pixels
    label       a caption above the panel
    tile        put the panels in a grid, row by row, each in a cell as large as the largest panel

Every position is in the source's own pixels, so a crop or a zoom never changes where an annotation goes: a source
pixel (x, y) of a panel lies at `offset + ((x, y) - crop[:2]) * scale` in the result, with the panel's `offset`,
`crop` and `scale` as the result gives them. Annotations are drawn after scaling, so lines and text stay sharp.

What it writes goes to `images/<tick>/<node_id>-<time>-<random>.png` in the conversation's folder, never over
another call's image. Camera sources get their tick from their snapshot path; processed sources inherit the
tick of their images folder. A composite goes under the newest source tick, or `unassigned` when no source
has one. The tick is that of the sources, not of the world when this tool runs.

`compose` makes the same image without saving it, for a node that draws on the conversation's images and keeps
what it draws where its messages refer to it (the action_review node, in a ref of its own).
"""

from __future__ import annotations

import json
import math
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Annotated, Any, Literal

from PIL import Image, ImageColor, ImageDraw, ImageFont, UnidentifiedImageError
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from emerge.agent.state import TurnContext
from emerge.agent.tool import Tool, ToolResult, tool
from emerge.exceptions import ToolError
from emerge.tools_library import LibraryDeps
from emerge.tools_library.files import relative_path, resolve_path
from robot.base.protocol.paths import body_dir, robot_dir, snapshot_tick

if TYPE_CHECKING:
    from pathlib import Path

# The longest side, in pixels, of a panel after scaling and of the whole result.
MAX_SIDE = 4096
# How annotations and captions are drawn, in pixels of the result.
LINE_WIDTH = 3
POINT_RADIUS = 6
ARROW_HEAD = 16
FONT_SIZE = 16
PADDING = 4
GAP = 8
BACKGROUND = "#202020"
_FONT = ImageFont.load_default(size=FONT_SIZE)
# How many points each kind of annotation takes.
_POINTS = {"point": 1, "text": 1, "box": 2, "line": 2, "arrow": 2}


class Annotation(BaseModel):
    """One thing drawn on a panel."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["point", "box", "line", "arrow", "text"] = Field(description="What to draw.")
    points: list[Annotated[list[float], Field(min_length=2, max_length=2)]] = Field(
        description="Where, as [x, y] pixels of the source image (x to the right, y down, from its top-left corner), "
        "whatever the crop and scale. One point for a point, or for text (where the text starts, its top-left); two "
        "for a box (opposite corners), a line, or an arrow (from the first point to the second, the head at the "
        "second)."
    )
    text: str | None = Field(
        default=None,
        description="What a text annotation writes; on the other kinds, an optional label drawn beside it.",
    )
    color: str = Field(default="red", description="A colour name (red, lime, yellow, cyan, white...) or #rrggbb.")

    @field_validator("color")
    @classmethod
    def known_color(cls, value: str) -> str:
        try:
            ImageColor.getrgb(value)
        except ValueError:
            raise ValueError(f"unknown colour {value!r}; give a name such as red or yellow, or #rrggbb") from None
        return value

    @model_validator(mode="after")
    def enough_points(self) -> Annotation:
        if len(self.points) != _POINTS[self.kind]:
            raise ValueError(f"a {self.kind} takes {_POINTS[self.kind]} [x, y] point(s); {len(self.points)} given")
        if self.kind == "text" and not self.text:
            raise ValueError("a text annotation needs its text")
        return self


class Panel(BaseModel):
    """One source image of the result, and what is done to it."""

    model_config = ConfigDict(extra="forbid")

    image: str = Field(
        description="The source image, relative to this conversation's folder or absolute inside it, e.g. a camera "
        "image as read_observation gives it, or an image this tool made."
    )
    crop: Annotated[list[int], Field(min_length=4, max_length=4)] | None = Field(
        default=None,
        description="[left, top, right, bottom] in source pixels, right and bottom excluded: 0 <= left < right <= "
        "width, 0 <= top < bottom <= height. The whole image when left out.",
    )
    scale: float = Field(
        default=1.0,
        gt=0,
        description="The factor the crop is resized by: 2 doubles its width and height (zooms in), 0.5 halves them.",
    )
    annotations: list[Annotation] = Field(
        default_factory=list, description="What to draw, in order, placed in source pixels."
    )
    label: str | None = Field(default=None, description="A caption above the panel, e.g. 'cam_head, before the grasp'.")


@tool
def image_process(ctx: TurnContext[LibraryDeps], panels: list[Panel], columns: int | None = None) -> ToolResult:
    """Make a new image out of images of this conversation's folder: crop a region, zoom in or out, draw points,
    boxes, lines, arrows and text on it, and put several images side by side, e.g. two cameras, or one camera
    before and after an action. The new image comes back so you see it, with its path, its size, and where each
    source went in it.

    It only moves and draws pixels: it does not detect, recognise or segment anything, and draws only where it is
    told. Take positions from an image you have seen, or work them out, e.g. a point projected into a camera
    with the matrices read_camera_geometry gives. The sources are never changed: every call writes a new PNG under
    images/<tick>/ in this conversation's folder, which later calls can take as a source. The folder follows
    the source image's snapshot tick, including when processing an image this tool made; several source ticks
    use the newest. Sources without a tick, such as reference images, go under images/unassigned/ when none
    of the panels has a tick. The filename includes the calling node's name and a unique suffix.

    Text, of annotations and labels alike, is drawn in Latin letters only: write it in English, as other
    scripts come out as boxes. The image you get back is sent again with your next requests, so crop to what
    matters and keep composites small.

    Each panel is done in this order: crop, scale, annotations, then its label above it. Every position, the
    crop box and the annotations' points alike, is in the source image's own pixels, whatever the crop and
    scale; an annotation entirely outside the crop is not seen, and the result lists it. The panels are then
    put in a grid, `columns` per row, row by row, each in a cell as large as the largest panel, from its
    top-left corner. In the result a source pixel (x, y) of a panel lies at offset + ((x, y) - crop[:2]) * scale,
    with that panel's offset, crop and scale ([x, y] factors) as the result gives them.

    Args:
        panels: The panels, in order; a single image is one panel.
        columns: How many panels a row of the grid holds; all of them in one row when left out.
    """
    root = ctx.deps.session_dir.resolve()
    canvas, report = compose(root, panels, columns)
    ticks: list[int] = []
    for entry in report:
        source = resolve_path(root, entry["source"])
        tick = None
        if source.is_relative_to(robot_dir(root)):
            body = source.relative_to(robot_dir(root)).parts[0]
            tick = snapshot_tick(body_dir(robot_dir(root), body), source)
        elif source.parent.parent == root / "images" and source.parent.name.isdigit():
            tick = int(source.parent.name)
        if tick is not None:
            ticks.append(tick)
    directory = str(max(ticks)) if ticks else "unassigned"
    name = f"{ctx.deps.node_id}-{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:8]}.png"
    target = root / "images" / directory / name
    target.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(target)
    shown = relative_path(root, target)
    result = {"image": shown, "size": list(canvas.size), "panels": report}
    return ToolResult(content=json.dumps(result, ensure_ascii=False), images=[shown])


def compose(root: Path, panels: list[Panel], columns: int | None = None) -> tuple[Image.Image, list[dict[str, Any]]]:
    """The image `image_process` makes of `panels`, `columns` to a row, unsaved; and, for each panel, its source
    (relative to `root`, the conversation's folder), size, crop, scale and offset in the image, its label, and the
    annotations outside its crop. Raises ToolError for panels it cannot make, saying which and why."""
    if not panels:
        raise ToolError("panels is empty; give one panel per source image")
    columns = len(panels) if columns is None else columns
    if not 1 <= columns <= len(panels):
        raise ToolError(f"columns is {columns}; it must be from 1 to {len(panels)}, the number of panels")
    done: list[Image.Image] = []
    report: list[dict[str, Any]] = []
    for number, panel in enumerate(panels):
        source = resolve_path(root, panel.image)
        if not source.is_file():
            problem = "does not exist" if not source.exists() else "is a directory"
            raise ToolError(f"panel {number}: {panel.image} {problem}")
        try:
            with Image.open(source) as opened:
                image = opened.convert("RGB")
        except UnidentifiedImageError:
            raise ToolError(f"panel {number}: {panel.image} is not an image") from None
        width, height = image.size
        left, top, right, bottom = panel.crop if panel.crop is not None else (0, 0, width, height)
        if not (0 <= left < right <= width and 0 <= top < bottom <= height):
            raise ToolError(
                f"panel {number}: crop {panel.crop} is not a box inside the {width}x{height} image {panel.image}; "
                f"give [left, top, right, bottom] with 0 <= left < right <= {width} and 0 <= top < bottom <= {height}"
            )
        size = (round((right - left) * panel.scale), round((bottom - top) * panel.scale))
        if min(size) < 1 or max(size) > MAX_SIDE:
            raise ToolError(
                f"panel {number}: scale {panel.scale} makes the {right - left}x{bottom - top} crop "
                f"{size[0]}x{size[1]}; "
                f"each side must be from 1 to {MAX_SIDE} pixels"
            )
        image = image.crop((left, top, right, bottom)).resize(size, Image.Resampling.LANCZOS)
        # The factors actually applied, after rounding the size to whole pixels.
        scale = (size[0] / (right - left), size[1] / (bottom - top))
        draw = ImageDraw.Draw(image)
        outside: list[int] = []
        for index, annotation in enumerate(panel.annotations):
            points = [((x - left) * scale[0], (y - top) * scale[1]) for x, y in annotation.points]
            xs, ys = [x for x, _ in points], [y for _, y in points]
            if max(xs) < 0 or min(xs) >= size[0] or max(ys) < 0 or min(ys) >= size[1]:
                outside.append(index)
            _annotate(draw, annotation, points)
        entry: dict[str, Any] = {
            "source": relative_path(root, source),
            "source_size": [width, height],
            "crop": [left, top, right, bottom],
            "scale": list(scale),
            "size": list(size),
        }
        if panel.label is not None:
            entry["label"] = panel.label
        if outside:
            entry["annotations_outside_crop"] = outside
        report.append(entry)
        done.append(image)
    band = FONT_SIZE + 2 * PADDING if any(panel.label is not None for panel in panels) else 0
    cell = (max(image.width for image in done), max(image.height for image in done) + band)
    rows = math.ceil(len(done) / columns)
    canvas_size = (columns * cell[0] + (columns - 1) * GAP, rows * cell[1] + (rows - 1) * GAP)
    if max(canvas_size) > MAX_SIDE:
        raise ToolError(
            f"the result would be {canvas_size[0]}x{canvas_size[1]}; each side must be at most {MAX_SIDE} pixels: "
            "scale the panels down or change columns"
        )
    canvas = Image.new("RGB", canvas_size, BACKGROUND)
    draw = ImageDraw.Draw(canvas)
    for number, (image, panel, entry) in enumerate(zip(done, panels, report)):
        x, y = (number % columns) * (cell[0] + GAP), (number // columns) * (cell[1] + GAP)
        if panel.label is not None:
            _write(draw, (x + PADDING, y + PADDING), panel.label, "white")
        canvas.paste(image, (x, y + band))
        entry["offset"] = [x, y + band]
    return canvas, report


TOOLS: list[Tool] = [image_process]


def _annotate(draw: ImageDraw.ImageDraw, annotation: Annotation, points: list[tuple[float, float]]) -> None:
    """Draw `annotation` at `points`, its points in the panel's pixels."""
    color = annotation.color
    match annotation.kind:
        case "point":
            x, y = points[0]
            dot = (x - POINT_RADIUS, y - POINT_RADIUS, x + POINT_RADIUS, y + POINT_RADIUS)
            draw.ellipse(dot, fill=color, outline="black", width=1)
            label_at = (x + POINT_RADIUS + PADDING, y - FONT_SIZE / 2)
        case "box":
            (x0, y0), (x1, y1) = points
            box = (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
            draw.rectangle(box, outline=color, width=LINE_WIDTH)
            label_at = (box[0], box[1] - FONT_SIZE - PADDING if box[1] >= FONT_SIZE + PADDING else box[3] + PADDING)
        case "line" | "arrow":
            (x0, y0), (x1, y1) = points
            draw.line(points, fill=color, width=LINE_WIDTH)
            if annotation.kind == "arrow":
                angle = math.atan2(y1 - y0, x1 - x0)
                head = [
                    (x1 - ARROW_HEAD * math.cos(angle + turn), y1 - ARROW_HEAD * math.sin(angle + turn))
                    for turn in (0.45, -0.45)
                ]
                draw.polygon([(x1, y1), *head], fill=color)
            label_at = ((x0 + x1) / 2 + PADDING, (y0 + y1) / 2 + PADDING)
        case "text":
            label_at = points[0]
    if annotation.text:
        _write(draw, label_at, annotation.text, color)


def _write(draw: ImageDraw.ImageDraw, xy: tuple[float, float], text: str, color: str) -> None:
    """`text` from `xy`, its top-left, outlined in black or white, whichever stands out against `color`."""
    red, green, blue = ImageColor.getrgb(color)[:3]
    outline = "black" if 0.299 * red + 0.587 * green + 0.114 * blue > 128 else "white"
    draw.text(xy, text, fill=color, font=_FONT, stroke_width=2, stroke_fill=outline)
