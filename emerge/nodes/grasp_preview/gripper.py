"""An arm's gripper as its body.json describes it, at a pose: what it would run into, what it would close on, and
where a camera would see it.

The parts are body.json's (`GripperPart`): meshes placed in the end effector's frame, the fingers moved by their
`opening` to the opening asked for, 1 wide open as the gripper comes in to a grasp. The checks take each part as the
space its mesh fills, cell by cell over the end effector's y-z plane (_CELL a side): in each cell, from the part's
nearest x to its farthest, one cell wider all round, so a grasp they pass does not touch; and between the fingers
as the box their inner faces span, as long and as high as both fingers are.

Drawing is the gripper as a translucent blue ghost in a camera image, the camera where it was: each triangle of
the meshes projected with the camera's intrinsics, nearer ones over farther ones, shaded by how it faces the light,
fainter where the camera's depth shows the scene in front of it, with a light outline around the whole. Where it
would cover the image at all (`raster`) is also where a camera sees the body's own gripper.
"""

from __future__ import annotations

from typing import Any

import cv2
import numpy as np
import trimesh

from robot.base.protocol.frames import pose_matrix

# Where the light falls from in the camera's frame, for shading: from above the camera and behind it.
_LIGHT = np.array([-0.35, -0.6, -0.72]) / np.linalg.norm([-0.35, -0.6, -0.72])
# The ghost's blue and its outline's, RGB.
_BLUE = np.array([40, 175, 215], dtype=float)
_OUTLINE = (110, 225, 255)
# How opaque the ghost is where the camera would see it, and where the scene stands in front of it.
_SEEN = 0.72
_HIDDEN = 0.25
# How far behind the depth image's surface, in metres, a triangle still counts as seen: the depth's own noise.
_NOISE = 0.006
# How near the camera, in metres, a triangle may come and still be drawn.
_NEAREST = 0.02
# The side of the cells over the y-z plane the parts are checked in, metres, and how many points are sampled on a
# part's surface to find in each cell how far along x it reaches.
_CELL = 0.002
_SAMPLES = 40_000


class Gripper:
    """One arm's gripper at `opening` (0 closed, 1 wide open), in its end effector's frame; `parts` as
    `RobotClient.read_body()` gives them. Raises ValueError for a gripper without exactly two fingers."""

    def __init__(self, parts: list[dict[str, Any]], opening: float) -> None:
        triangles, fingers = [], []
        # Per part, the cell its x spans start at, and per cell the nearest and the farthest x the part reaches
        # (inf and -inf where it does not reach).
        self.spans: list[tuple[np.ndarray, np.ndarray, np.ndarray]] = []
        for part in parts:
            mesh = trimesh.load(part["mesh"], force="mesh")
            placed = pose_matrix(part["pose"])
            placed[:3, 3] += np.asarray(part["opening"]) * opening
            vertices = mesh.vertices @ placed[:3, :3].T + placed[:3, 3]
            triangles.append(vertices[mesh.faces])
            if any(part["opening"]):
                fingers.append([vertices.min(0), vertices.max(0)])
            surface = trimesh.sample.sample_surface(trimesh.Trimesh(vertices, mesh.faces), _SAMPLES, seed=0)[0]
            cells = np.floor(surface[:, 1:] / _CELL).astype(int)
            # A cell of margin all round, so the spans can be widened into it.
            origin = cells.min(0) - 1
            nearest = np.full(cells.max(0) - origin + 2, np.inf, np.float32)
            farthest = np.full(nearest.shape, -np.inf, np.float32)
            np.minimum.at(nearest, tuple((cells - origin).T), surface[:, 0])
            np.maximum.at(farthest, tuple((cells - origin).T), surface[:, 0])
            # Each cell takes its neighbours' reach too: it closes gaps between the samples and leaves a cell to spare.
            square = np.ones((3, 3), np.uint8)
            self.spans.append((origin, cv2.erode(nearest, square), cv2.dilate(farthest, square)))
        if len(fingers) != 2:
            raise ValueError(f"a gripper of two fingers is drawn and checked here, and this one has {len(fingers)}")
        # Every triangle of every part, N×3×3, metres in the end effector's frame.
        self.triangles = np.concatenate(triangles)
        low, high = sorted(np.array(fingers), key=lambda box: box[0, 1])
        # The box between the fingers: from the lower finger's inner face to the higher one's, where both are.
        self.between = np.array([
            [max(low[0, 0], high[0, 0]), low[1, 1], max(low[0, 2], high[0, 2])],
            [min(low[1, 0], high[1, 0]), high[0, 1], min(low[1, 2], high[1, 2])],
        ])
        # How far the fingertips reach along x, and how far apart the fingers' inner faces are, metres.
        self.tip = float(max(low[1, 0], high[1, 0]))
        self.width = float(self.between[1, 1] - self.between[0, 1])

    def check(
        self, poses: np.ndarray, scene: np.ndarray, target: np.ndarray, approach: float
    ) -> tuple[np.ndarray, np.ndarray]:
        """For each pose (M×4×4, the end effector in the points' frame): how many points of `scene` (P×3) the
        gripper runs into there or on its way in, straight along its x from `approach` metres behind; and how many
        points of `target` (Q×3) lie between its fingers, which it would close on."""
        rotations, positions = poses[:, :3, :3], poses[:, None, :3, 3]
        local = (scene[None] - positions) @ rotations
        hit = np.zeros(local.shape[:2], bool)
        for origin, nearest, farthest in self.spans:
            cells = np.floor(local[..., 1:] / _CELL).astype(int) - origin
            inside = ((cells >= 0) & (cells < nearest.shape)).all(-1)
            y, z = cells[inside].T
            x = local[..., 0][inside]
            # On its way in the part passes every x from `approach` behind where it ends up.
            hit[inside] |= (x >= nearest[y, z] - approach) & (x <= farthest[y, z])
        runs_into = hit.sum(1)
        local = (target[None] - positions) @ rotations
        closes_on = ((local >= self.between[0]) & (local <= self.between[1])).all(-1).sum(1)
        return runs_into, closes_on

    def draw_pose(
        self, rgb: np.ndarray, depth: np.ndarray, intrinsics: np.ndarray, pose: np.ndarray, approach: float
    ) -> np.ndarray | None:
        """Open gripper at a camera-frame pose, with the fingertip span and approach in metres projected on `rgb`.
        Returns None when the midpoint at the tips is out of view. The guides stay visible through occlusion."""
        middle = self.between.mean(0)
        middle[0] = self.tip
        center = pose[:3, :3] @ middle + pose[:3, 3]
        half = pose[:3, 1] * (self.width / 2)
        start = center - approach * pose[:3, 0]
        points = np.array([center, center - half, center + half, start])
        visible = points[:, 2] > _NEAREST
        if not visible[0]:
            return None
        projected = points @ intrinsics.T
        pixels = np.zeros((4, 2), dtype=int)
        pixels[visible] = np.rint(projected[visible, :2] / projected[visible, 2:]).astype(int)
        tip, left, right, behind = pixels
        height, width = depth.shape
        if not (0 <= tip[0] < width and 0 <= tip[1] < height):
            return None
        drawn = self.draw(rgb, depth, intrinsics, pose)
        # A head-on approach has no reliable direction in the image.
        arrow = visible[3] and np.linalg.norm(behind - tip) >= 8
        for thickness, span, direction in [(5, (23, 29, 40), (23, 29, 40)), (2, (255, 227, 64), (255, 110, 36))]:
            if visible[1] and visible[2]:
                cv2.line(drawn, left, right, span, thickness, cv2.LINE_AA)
                for end in (left, right):
                    cv2.circle(drawn, end, thickness + 1, span, -1, cv2.LINE_AA)
            if arrow:
                cv2.arrowedLine(drawn, behind, tip, direction, thickness, cv2.LINE_AA, tipLength=0.3)
            cv2.circle(drawn, tip, thickness + 1, span, -1, cv2.LINE_AA)
        return drawn

    def draw(self, canvas: np.ndarray, depth: np.ndarray, intrinsics: np.ndarray, pose: np.ndarray) -> np.ndarray:
        """`canvas`, the camera's image at any whole multiple of the depth image's size, with the gripper drawn on
        it at `pose` (4×4, the end effector in the camera's frame). The camera's `intrinsics` are those of the depth
        image; `depth` is in metres, NaN where nothing was measured."""
        height, width = canvas.shape[:2]
        scaled = intrinsics.astype(float)
        scaled[:2] *= width / depth.shape[1]
        shown, distance, shade = self.raster(height, width, scaled, pose)
        mask = shown >= 0
        if not mask.any():
            return canvas.copy()
        scene = cv2.resize(np.nan_to_num(depth, nan=np.inf), (width, height), interpolation=cv2.INTER_NEAREST)
        hidden = scene < np.where(mask, distance[shown], np.inf) - _NOISE
        alpha = np.where(mask, np.where(hidden, _HIDDEN, _SEEN), 0.0)[..., None]
        drawn = (canvas * (1 - alpha) + shade[shown, None] * _BLUE * alpha).astype(np.uint8)
        contours, _ = cv2.findContours(mask.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
        cv2.drawContours(drawn, contours, -1, _OUTLINE, max(2, round(width / depth.shape[1])), cv2.LINE_AA)
        return drawn

    def raster(
        self, height: int, width: int, intrinsics: np.ndarray, pose: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """The gripper at `pose` (4×4, the end effector in the camera's frame) as a camera with `intrinsics` would
        see it in a height×width image: which of its triangles each pixel shows, -1 for none, the nearest on top;
        and each triangle's distance from the camera and its shade."""
        corners = self.triangles @ pose[:3, :3].T + pose[:3, 3]
        corners = corners[(corners[:, :, 2] > _NEAREST).all(1)]
        pixels = corners[:, :, :2] / corners[:, :, 2:] * intrinsics[[0, 1], [0, 1]] + intrinsics[[0, 1], [2, 2]]
        normals = np.cross(corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 0])
        normals /= np.linalg.norm(normals, axis=1, keepdims=True) + 1e-12
        distance = corners[:, :, 2].mean(1)
        shown = np.full((height, width), -1, np.int32)
        for index in np.argsort(-distance):
            cv2.fillConvexPoly(shown, np.round(pixels[index] * 16).astype(np.int32), int(index), cv2.LINE_8, shift=4)
        return shown, distance, 0.3 + 0.7 * np.abs(normals @ _LIGHT)
