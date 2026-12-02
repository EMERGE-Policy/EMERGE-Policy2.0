"""Show the target gripper's pose against the colour and depth of one camera snapshot.

The outline is a schematic parallel gripper in the end-effector frame. Its origin is the grasp point, x is
the approach direction, and the fingers open along y. Depth labels describe visibility from this camera.
"""

from __future__ import annotations

import json
import math
from itertools import groupby
from typing import Annotated

import numpy as np
from PIL import Image
from pydantic import Field, FiniteFloat

from emerge.agent.state import TurnContext
from emerge.agent.tool import Tool, ToolResult, tool
from emerge.exceptions import ToolError
from emerge.nodes.robot_agent.tools import RobotAgentDeps
from emerge.tools_library.files import relative_path, resolve_path
from emerge.tools_library.images import Annotation, Panel, image_process
from robot import RobotClient, body_names
from robot.base.protocol.frames import pose_matrix

# Grasp centre, two fingers, their bridge, and an arrow along the approach axis, in metres.
_SEGMENTS = np.array([
    [(0, 0, 0), (0, 0, 0)],
    [(-0.06, -0.035, 0), (0.025, -0.035, 0)],
    [(-0.06, 0.035, 0), (0.025, 0.035, 0)],
    [(-0.06, -0.035, 0), (-0.06, 0.035, 0)],
    [(0, 0, 0), (0.055, 0, 0)],
    [(0.055, 0, 0), (0.035, 0.015, 0)],
    [(0.055, 0, 0), (0.035, -0.015, 0)],
])
# Metres along the optical axis. Keep a small margin at the measured surface.
_DEPTH_MARGIN = 0.01
_COLOURS = {"visible": "#55ff88", "occluded": "#ff9e42", "unknown": "#e5e7eb"}


def _sample_segment(
    endpoints: np.ndarray, intrinsics: np.ndarray, width: int, height: int
) -> tuple[np.ndarray, np.ndarray] | None:
    """Pixel positions and optical-axis depths of one camera-frame segment inside the image."""
    projected = endpoints @ intrinsics.T
    x, y, z = projected.T
    # The image bounds are planes before the perspective divide. Clip there to keep sampling bounded.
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
    # Along a projected line, inverse depth interpolates linearly in image coordinates.
    inverse_depths = np.linspace(1 / clipped[0, 2], 1 / clipped[1, 2], steps + 1)
    return np.linspace(*pixels, steps + 1), 1 / inverse_depths


def _sample_labels(pixels: np.ndarray, depths: np.ndarray, depth: np.ndarray | None) -> np.ndarray:
    """The depth label at each sampled image position."""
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
    """The visible-in-frame portions of the schematic in image pixels, with their camera depths."""
    camera_from_gripper = np.linalg.solve(extrinsics, pose_matrix(pose))
    segments = _SEGMENTS @ camera_from_gripper[:3, :3].T + camera_from_gripper[:3, 3]
    projected = []
    for segment in segments:
        samples = _sample_segment(segment, intrinsics, width, height)
        if samples is not None:
            projected.append(samples)
    return projected


@tool
def grasp_preview(
    ctx: TurnContext[RobotAgentDeps],
    body: str,
    image: str,
    pose: Annotated[list[FiniteFloat], Field(min_length=7, max_length=7)],
) -> ToolResult:
    """Show a target gripper's grasp point, fingers and approach direction on a camera image before moving.

    The same snapshot supplies the camera matrices and depth. The preview labels sampled parts of the schematic
    visible, occluded or unknown and returns their counts. The outline shows the target pose with a fixed
    opening. Its depth labels are visibility from this view. All counts are zero if the outline is out of view.

    Args:
        body: The body, as list_bodies names it.
        image: The original camera image path from read_observation for this body.
        pose: Target grasp pose [x, y, z, qw, qx, qy, qz] in the body's frame, with the position in metres.
    """
    session_dir = ctx.deps.session_dir
    if body not in body_names(session_dir):
        raise ToolError(f"unknown body {body!r}; use a name from list_bodies")
    path = resolve_path(session_dir, image)
    _, camera, entry = RobotClient(session_dir, body).read_camera_snapshot(path)
    with Image.open(path) as source:
        width, height = source.size
    depth = None
    if entry["depth"] is not None:
        with np.load(resolve_path(session_dir, entry["depth"])) as archive:
            depth = archive["depth"]
        if depth.shape != (height, width):
            raise ToolError(f"depth shape {depth.shape} does not match the image height and width {(height, width)}")
    segments = _project_gripper(pose, np.asarray(entry["intrinsics"]), np.asarray(entry["extrinsics"]), width, height)
    counts = dict.fromkeys(_COLOURS, 0)
    annotations = []
    for pixels, depths in segments:
        labels = _sample_labels(pixels, depths, depth)
        for label, group in groupby(zip(labels, pixels.tolist()), key=lambda sample: sample[0]):
            points = [point for _, point in group]
            counts[label] += len(points)
            annotations.append(Annotation(
                kind="line",
                points=[points[0], points[-1]],
                color=_COLOURS[label],
            ))
    for row, (label, colour) in enumerate(_COLOURS.items()):
        annotations.append(Annotation(kind="text", points=[[4, 4 + 16 * row]], text=label, color=colour))
    preview = image_process.fn(ctx, [Panel(image=str(path), annotations=annotations, label=camera)])
    return ToolResult(content=json.dumps({
        "image": preview.images[0],
        "source": relative_path(session_dir, path),
        "camera": camera,
        "visibility": counts,
    }), images=preview.images)


TOOLS: list[Tool] = [grasp_preview]
