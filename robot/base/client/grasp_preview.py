"""Project a schematic parallel-jaw gripper into one RGB-D camera snapshot.

The target is the grasp centre. Its x axis points through the fingers and its y axis is the jaw opening direction.
The camera extrinsics take the OpenCV optical frame to the body's frame. Measured depths are optical z in metres.
The preview describes depth ordering in the image.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

import numpy as np

# Keep clipped line endpoints away from the singular projection at optical z = 0.
_NEAR_DEPTH = 1e-9


def project_grasp(
    target: np.ndarray,
    intrinsics: Sequence[Sequence[float]],
    extrinsics: Sequence[Sequence[float]],
    depth: np.ndarray,
    jaw_width: float,
    finger_length: float,
    tolerance: float,
) -> dict[str, Any]:
    """Projected segments and grasp centre for a target-to-body matrix, in source-image pixels.

    `jaw_width` is the separation of the fingers, `finger_length` the palm-to-centre distance, and `tolerance`
    the depth comparison tolerance, in metres. Edges are clipped to the camera's view and sampled in pixel
    space. The depth at each sample is compared to the nearest measured pixel. Missing depth and off-image
    centre coordinates are None. Raises ValueError for invalid dimensions, calibration or transforms.
    """
    if not all(math.isfinite(value) and value > 0 for value in (jaw_width, finger_length)):
        raise ValueError("jaw_width and finger_length must be finite positive metres")
    if not math.isfinite(tolerance) or tolerance < 0:
        raise ValueError("tolerance must be finite non-negative metres")
    if depth.ndim != 2 or not depth.size or depth.dtype.kind not in "fiu":
        raise ValueError("depth must be a non-empty two-dimensional numeric image")

    calibration = np.asarray(intrinsics, dtype=float)
    camera_to_body = np.asarray(extrinsics, dtype=float)
    if (calibration.shape != (3, 3) or not np.all(np.isfinite(calibration))
            or not np.array_equal(calibration[2], [0, 0, 1]) or calibration[0, 0] <= 0 or calibration[1, 1] <= 0):
        raise ValueError("intrinsics must be a finite 3x3 optical calibration matrix")
    if any(matrix.shape != (4, 4) or not np.all(np.isfinite(matrix)) for matrix in (target, camera_to_body)):
        raise ValueError("target and extrinsics must be finite 4x4 transforms")

    height, width = depth.shape
    image_max = np.array([width - 1, height - 1])
    half = jaw_width / 2
    arrow_size = min(jaw_width / 4, finger_length * 0.15)
    # The palm is behind the grasp centre. Two short edges at the shaft's tip make the approach direction visible.
    points = np.array([
        [-finger_length, -half, 0],
        [-finger_length, half, 0],
        [0, -half, 0],
        [0, half, 0],
        [-1.5 * finger_length, 0, 0],
        [-finger_length, 0, 0],
        [-finger_length - arrow_size, -arrow_size, 0],
        [-finger_length - arrow_size, arrow_size, 0],
        [-finger_length, 0, 0.5 * finger_length],
        [0, 0, 0],
    ])
    edges = [
        (0, 1, "palm"), (0, 2, "finger"), (1, 3, "finger"),
        (4, 5, "approach"), (6, 5, "approach"), (7, 5, "approach"), (5, 8, "z_axis"),
    ]
    try:
        camera_target = np.linalg.solve(camera_to_body, target)
    except np.linalg.LinAlgError:
        raise ValueError("extrinsics must be invertible") from None
    with np.errstate(over="ignore", invalid="ignore"):
        camera = points @ camera_target[:3, :3].T + camera_target[:3, 3]
        projected = camera @ calibration.T
    if not np.all(np.isfinite(projected)):
        raise ValueError("gripper projection exceeds the finite range of the camera coordinates")

    segments: list[dict[str, Any]] = []
    for start, end, part in edges:
        clipped = _clip_edge(projected[[start, end]], image_max)
        if clipped is None:
            continue
        pixels, depths = clipped
        span = pixels[1] - pixels[0]
        # At most half a pixel per sample along either image axis, regardless of the unprojected edge length.
        count = max(1, math.ceil(2 * np.max(np.abs(span))))
        bounds = np.linspace(0.0, 1.0, count + 1)
        midpoints = (bounds[:-1] + bounds[1:]) / 2
        # Pixel-space interpolation is linear in inverse depth. Scale the reciprocals to preserve their range.
        nearer_depth = min(depths)
        inverse_start, inverse_end = nearer_depth / depths
        optical_depths = nearer_depth / ((1 - midpoints) * inverse_start + midpoints * inverse_end)
        ordering, _ = _depth_order(depth, pixels[0] + midpoints[:, None] * span, optical_depths, tolerance)
        changes = np.flatnonzero(ordering[:-1] != ordering[1:]) + 1
        boundaries = np.concatenate(([0], changes, [count]))
        for first, last in zip(boundaries[:-1], boundaries[1:]):
            ends = pixels[0] + bounds[[first, last], None] * span
            segments.append({"part": part, "visibility": str(ordering[first]), "points": ends.tolist()})

    center = projected[-1]
    z = float(center[2])
    result: dict[str, Any] = {
        "pixel": None, "camera_depth": z, "observed_depth": None, "depth_delta": None, "visibility": "out_of_view",
    }
    if z > 0 and np.all(center[:2] >= 0):
        with np.errstate(over="ignore"):
            pixel = center[:2] / z
        if np.all(pixel <= image_max):
            ordering, measured = _depth_order(depth, pixel[None, :], np.array([z]), tolerance)
            observed = float(measured[0]) if ordering[0] != "unknown" else None
            result.update(pixel=pixel.tolist(), observed_depth=observed,
                          depth_delta=z - observed if observed is not None else None, visibility=str(ordering[0]))
    return {"segments": segments, "center": result}


def _clip_edge(projected: np.ndarray, image_max: np.ndarray) -> tuple[np.ndarray, np.ndarray] | None:
    """Clip one edge in homogeneous image coordinates, then return its pixel endpoints and optical depths."""
    z = projected[:, 2]
    xy = projected[:, :2]
    # Each view bound is a linear half-space before perspective division, e.g. 0 <= X <= (width - 1) * Z.
    # Normalize the edge as a whole so products and differences remain finite with extreme coordinates.
    scale = max(1.0, float(np.max(np.abs(projected))))
    scaled_z, scaled_xy = z / scale, xy / scale
    inside_planes = np.column_stack((
        scaled_z - _NEAR_DEPTH / scale, scaled_xy, scaled_z[:, None] * image_max - scaled_xy,
    ))
    start, end = 0.0, 1.0
    for near, far in inside_planes.T:
        if near < 0 and far < 0:
            return None
        if near < 0:
            start = max(start, near / (near - far))
        elif far < 0:
            end = min(end, near / (near - far))
    if start >= end:
        return None
    fractions = np.array([start, end])[:, None]
    clipped = (1 - fractions) * projected[0] + fractions * projected[1]
    depths = clipped[:, 2]
    if np.any(depths <= 0):
        return None
    pixels = np.clip(clipped[:, :2] / depths[:, None], 0, image_max)
    return pixels, depths


def _depth_order(
    depth: np.ndarray, pixels: np.ndarray, optical_depths: np.ndarray, tolerance: float,
) -> tuple[np.ndarray, np.ndarray]:
    """Depth ordering against the nearest measured pixels."""
    columns, rows = np.rint(pixels).astype(np.intp).T
    with np.errstate(over="ignore"):
        measured = depth[rows, columns].astype(float)
        occluded = optical_depths > measured + tolerance
    known = np.isfinite(measured) & (measured > 0)
    return np.where(known, np.where(occluded, "occluded", "visible"), "unknown"), measured
