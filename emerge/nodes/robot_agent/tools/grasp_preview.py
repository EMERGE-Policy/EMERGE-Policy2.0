"""Drawing a target gripper pose on a camera snapshot's image against the depth taken with it.

Where a connected `grasp_preview` node proposes grasp poses on an object in a wrist camera's image through the
model services, the `grasp_preview` tool here checks a pose the agent already has — worked out from `locate_pixels`
and `compute`, on any camera of the body, with no model service — before an arm is sent there.

The schematic is a parallel gripper of fixed opening in the end effector's frame: its origin is the grasp point
between the fingers, x points out through the fingers, and y is the direction they close along (`point-and-grasp`).
`RobotClient.read_camera` ties the image to the calibration and depth of its own snapshot, even after a wrist camera
has moved with its arm. Sampled points along the projected segments are marked `visible`, `occluded` where the
snapshot's depth stands in front of them, or `unknown` where no depth was measured, and drawn on a copy through
`image_process`.
"""

from __future__ import annotations

import json
import math
from itertools import groupby
from typing import Annotated

import numpy as np
from PIL import Image
from pydantic import Field, FiniteFloat
from robot import RobotClient
from robot.base.protocol.frames import pose_matrix

from emerge.agent.state import TurnContext
from emerge.agent.tool import Tool, ToolResult, tool
from emerge.nodes.deps import NodeAgentDeps
from emerge.tools_library.files import relative_path, resolve_path
from emerge.tools_library.images import Annotation, Panel, image_process

# Grasp point, two fingers (7 cm apart), their bridge, and an arrow along x (forward), metres in the end-effector frame.
_SEGMENTS = np.array([
    [(0.0, 0.0, 0.0), (0.0, 0.0, 0.0)],
    [(-0.06, -0.035, 0.0), (0.025, -0.035, 0.0)],
    [(-0.06, 0.035, 0.0), (0.025, 0.035, 0.0)],
    [(-0.06, -0.035, 0.0), (-0.06, 0.035, 0.0)],
    [(0.0, 0.0, 0.0), (0.055, 0.0, 0.0)],
    [(0.055, 0.0, 0.0), (0.035, 0.015, 0.0)],
    [(0.055, 0.0, 0.0), (0.035, -0.015, 0.0)],
])
# How far behind the measured surface along the camera's z axis, in metres, a sample still counts as visible.
_DEPTH_MARGIN = 0.01
# How each visibility label is drawn on the preview image.
_COLOURS = {"visible": "#55ff88", "occluded": "#ff9e42", "unknown": "#e5e7eb"}


def _sample_segment(
    endpoints: np.ndarray, intrinsics: np.ndarray, width: int, height: int
) -> tuple[np.ndarray, np.ndarray] | None:
    """Pixels and camera-z depths sampled at <= 1 px spacing along the in-frame part of one 3D segment, or None."""
    projected = endpoints @ intrinsics.T
    x, y, z = projected.T
    # Frustum faces are planes before perspective division; clip there so behind-camera points never divide by <= 0.
    planes = (z - 1e-6, x, (width - 1) * z - x, y, (height - 1) * z - y)
    start, end = 0.0, 1.0
    for first, last in planes:
        if first < 0 and last < 0:
            return None
        if first < 0:
            start = max(start, first / (first - last))
        elif last < 0:
            end = min(end, first / (first - last))
    if start > end:
        return None
    clipped = projected[0] + np.array([start, end])[:, None] * (projected[1] - projected[0])
    pixels = clipped[:, :2] / clipped[:, 2, None]
    steps = math.ceil(np.max(np.abs(pixels[1] - pixels[0])))
    if steps == 0:
        return pixels[:1], np.array([clipped[:, 2].min()])
    # Inverse depth varies linearly with screen coordinates along a perspective-projected segment.
    inverse_depths = np.linspace(1.0 / clipped[0, 2], 1.0 / clipped[1, 2], steps + 1)
    return np.linspace(*pixels, steps + 1), 1.0 / inverse_depths


def _sample_labels(pixels: np.ndarray, depths: np.ndarray, depth: np.ndarray | None) -> np.ndarray:
    """Visibility label (`visible`, `occluded`, or `unknown`) at each sampled pixel against `depth`."""
    labels = np.full(len(pixels), "unknown", dtype="<U8")
    if depth is not None:
        columns, rows = np.rint(pixels).astype(int).T
        measured = depth[rows, columns]
        valid = np.isfinite(measured) & (measured > 0)
        labels[valid] = np.where(depths[valid] > measured[valid] + _DEPTH_MARGIN, "occluded", "visible")
    return labels


def _project_gripper(
    pose: list[float], intrinsics: np.ndarray, extrinsics: np.ndarray, width: int, height: int
) -> list[tuple[np.ndarray, np.ndarray]]:
    """Sampled pixel positions and camera-z depths for each in-frame segment of the schematic gripper at `pose`."""
    camera_from_gripper = np.linalg.solve(extrinsics, pose_matrix(pose))
    segments = _SEGMENTS @ camera_from_gripper[:3, :3].T + camera_from_gripper[:3, 3]
    return [
        samples
        for segment in segments
        if (samples := _sample_segment(segment, intrinsics, width, height)) is not None
    ]


@tool
def grasp_preview(
    ctx: TurnContext[NodeAgentDeps],
    body: str,
    image: str,
    pose: Annotated[list[FiniteFloat], Field(min_length=7, max_length=7)],
) -> ToolResult:
    """Draw a target end-effector pose on a camera image — its grasp point, two fingers (fixed 7 cm opening) and
    forward arrow — and check it against the depth taken with that image before sending an arm there.

    The calibration and depth come from the snapshot `image` belongs to, even if a wrist camera has moved since.
    Sampled parts of the schematic are coloured `visible`, `occluded` (behind what the camera's depth measured) or
    `unknown` (where no depth was measured), and their sample counts come back with the preview image; all counts
    are zero when the pose lies outside the view. Visibility is from this camera alone.

    Args:
        body: The body, as list_bodies names it.
        image: A camera image of that body, its path as read_observation gave it.
        pose: End-effector pose [x, y, z, qw, qx, qy, qz] in the body's frame (metres), as move_ee takes it.
    """
    session_dir = ctx.deps.session_dir
    path = resolve_path(session_dir, image)
    entry = RobotClient(session_dir, body).read_camera(path)
    camera = entry["camera"]
    source = relative_path(session_dir, path)
    with Image.open(path) as picture:
        width, height = picture.size
    depth = None
    if entry["depth"] is not None:
        with np.load(entry["depth"]) as archive:
            depth = archive["depth"]
    segments = _project_gripper(pose, np.asarray(entry["intrinsics"]), np.asarray(entry["extrinsics"]), width, height)
    counts = dict.fromkeys(_COLOURS, 0)
    annotations: list[Annotation] = []
    for pixels, depths in segments:
        labels = _sample_labels(pixels, depths, depth)
        for label, group in groupby(zip(labels, pixels.tolist()), key=lambda sample: sample[0]):
            points = [point for _, point in group]
            counts[label] += len(points)
            annotations.append(Annotation(kind="line", points=[points[0], points[-1]], color=_COLOURS[label]))
    annotations += [
        Annotation(kind="text", points=[[4, 4 + 16 * row]], text=label, color=colour)
        for row, (label, colour) in enumerate(_COLOURS.items())
    ]
    preview = image_process.fn(ctx, [Panel(image=source, annotations=annotations, label=camera)])
    return ToolResult(
        content=json.dumps({
            "image": json.loads(preview.content)["image"],
            "source": source,
            "camera": camera,
            "visibility": counts,
        }, ensure_ascii=False),
        images=preview.images,
    )


TOOLS: list[Tool] = [grasp_preview]
