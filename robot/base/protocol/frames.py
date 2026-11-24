"""Poses in a body's frame, and in the world's.

A body works in its own frame, placed in the world by its `base_pose` (see `protocol.manifest`): what it
reads (end-effector poses, camera extrinsics) and what it sends (a `move_ee` pose) are in that frame, so it
never needs to know where its base stands, nor where the others do. A body without a `base_pose` works in
the world frame, and nothing here changes a pose for it.

A pose is [x, y, z, qw, qx, qy, qz]; a matrix is 4x4, as the driver gives them. The simulation turns what
the driver says (world) into the body's frame when it publishes, and what a node sends back into the world
before the driver sees it, with the same two functions on both sides. emerge's `compute` tool hands
`pose_to_body`, `pose_to_world`, `pose_matrix` and `matrix_pose` to agents, so what they work out is what the
simulation does.
"""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np


def pose_to_body(base_pose: Sequence[float] | None, pose: Sequence[float]) -> list[float]:
    """`pose`, given in the world frame, in the frame of the body whose base is `base_pose`."""
    if base_pose is None:
        return [float(item) for item in pose]
    rotation = _rotation(base_pose[3:])
    position = rotation.T @ (np.asarray(pose[:3], dtype=float) - np.asarray(base_pose[:3], dtype=float))
    orientation = _multiply(_conjugate(base_pose[3:]), pose[3:])
    return [float(item) for item in (*position, *orientation)]


def pose_to_world(base_pose: Sequence[float] | None, pose: Sequence[float]) -> list[float]:
    """`pose`, given in the frame of the body whose base is `base_pose`, in the world frame."""
    if base_pose is None:
        return [float(item) for item in pose]
    rotation = _rotation(base_pose[3:])
    position = rotation @ np.asarray(pose[:3], dtype=float) + np.asarray(base_pose[:3], dtype=float)
    orientation = _multiply(base_pose[3:], pose[3:])
    return [float(item) for item in (*position, *orientation)]


def matrix_to_body(base_pose: Sequence[float] | None, matrix: Sequence[Sequence[float]]) -> list[list[float]]:
    """A 4x4 camera-to-world matrix as camera-to-body: the camera placed in the body's frame."""
    matrix = np.asarray(matrix, dtype=float)
    if base_pose is None:
        return matrix.tolist()
    return (np.linalg.inv(pose_matrix(base_pose)) @ matrix).tolist()


def pose_matrix(pose: Sequence[float]) -> np.ndarray:
    """The 4x4 matrix of `pose` [x, y, z, qw, qx, qy, qz]: it takes a point given in the frame the pose places
    to the frame the pose is given in, as `pose_matrix(pose) @ [x, y, z, 1]`."""
    matrix = np.eye(4)
    matrix[:3, :3] = _rotation(pose[3:])
    matrix[:3, 3] = pose[:3]
    return matrix


def matrix_pose(matrix: Sequence[Sequence[float]]) -> list[float]:
    """The pose [x, y, z, qw, qx, qy, qz] of a 4x4 matrix, the inverse of `pose_matrix`: its last column is the
    position, its rotation's columns are where the frame's x, y and z axes point.

    Axes that are not quite perpendicular or unit long are taken as the nearest rotation. Raises ValueError for
    axes that are left-handed (z is not x × y) or do not span three directions.
    """
    matrix = np.asarray(matrix, dtype=float)
    u, singular, vt = np.linalg.svd(matrix[:3, :3])
    rotation = u @ vt
    if singular.min() < 1e-6 or np.linalg.det(rotation) < 0:
        raise ValueError("the rotation's columns must be three right-handed axes (z = x × y)")
    # Shepperd's method: start from the largest of w, x, y, z, so nothing is divided by a small number.
    (r00, r01, r02), (r10, r11, r12), (r20, r21, r22) = rotation
    candidates = [1 + r00 + r11 + r22, 1 + r00 - r11 - r22, 1 - r00 + r11 - r22, 1 - r00 - r11 + r22]
    largest = int(np.argmax(candidates))
    s = 2 * np.sqrt(candidates[largest])
    quaternion = {
        0: [s / 4, (r21 - r12) / s, (r02 - r20) / s, (r10 - r01) / s],
        1: [(r21 - r12) / s, s / 4, (r01 + r10) / s, (r02 + r20) / s],
        2: [(r02 - r20) / s, (r01 + r10) / s, s / 4, (r12 + r21) / s],
        3: [(r10 - r01) / s, (r02 + r20) / s, (r12 + r21) / s, s / 4],
    }[largest]
    if quaternion[0] < 0:
        quaternion = [-item for item in quaternion]
    return [float(item) for item in (*matrix[:3, 3], *_unit(quaternion))]


def _rotation(quaternion: Sequence[float]) -> np.ndarray:
    w, x, y, z = _unit(quaternion)
    return np.array([
        [1 - 2 * (y * y + z * z), 2 * (x * y - w * z), 2 * (x * z + w * y)],
        [2 * (x * y + w * z), 1 - 2 * (x * x + z * z), 2 * (y * z - w * x)],
        [2 * (x * z - w * y), 2 * (y * z + w * x), 1 - 2 * (x * x + y * y)],
    ])


def _multiply(a: Sequence[float], b: Sequence[float]) -> list[float]:
    """The Hamilton product a * b of two quaternions [w, x, y, z]; the result is a unit one."""
    aw, ax, ay, az = _unit(a)
    bw, bx, by, bz = _unit(b)
    return list(_unit([
        aw * bw - ax * bx - ay * by - az * bz,
        aw * bx + ax * bw + ay * bz - az * by,
        aw * by - ax * bz + ay * bw + az * bx,
        aw * bz + ax * by - ay * bx + az * bw,
    ]))


def _conjugate(quaternion: Sequence[float]) -> list[float]:
    w, x, y, z = quaternion
    return [w, -x, -y, -z]


def _unit(quaternion: Sequence[float]) -> np.ndarray:
    value = np.asarray(quaternion, dtype=float)
    return value / np.linalg.norm(value)
