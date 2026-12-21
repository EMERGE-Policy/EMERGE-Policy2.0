from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path
from typing import Any

import numpy as np
import trimesh
from PIL import Image
from pydantic import ValidationError

from emerge.nodes.grasp_preview.gripper import Gripper
from emerge.nodes.grasp_preview.node import GraspPreviewNode, _pose_preview, _preview
from robot.base.protocol.fileio import write_json


def _pose(z: float, turn_right_deg: float = 0.0) -> list[float]:
    """An end effector at the camera centre looking along +z, optionally yawed right about camera y."""
    radians = math.radians(-90 + turn_right_deg)
    return [0.0, 0.0, z, math.cos(radians / 2), 0.0, math.sin(radians / 2), 0.0]


def _point_cloud(depth: np.ndarray, intrinsics: np.ndarray) -> np.ndarray:
    rows, columns = np.indices(depth.shape)
    x = (columns - intrinsics[0, 2]) * depth / intrinsics[0, 0]
    y = (rows - intrinsics[1, 2]) * depth / intrinsics[1, 1]
    return np.stack((x, y, depth), axis=-1)


class GraspPosePreviewTests(unittest.IsolatedAsyncioTestCase):
    WIDTH, HEIGHT = 192, 144
    INTRINSICS = np.array([[220.0, 0.0, 96.0], [0.0, 220.0, 72.0], [0.0, 0.0, 1.0]])

    @classmethod
    def setUpClass(cls) -> None:
        cls._temporary = tempfile.TemporaryDirectory()
        root = Path(cls._temporary.name)
        part_paths = []
        for index in range(2):
            box = trimesh.creation.box(extents=(0.06, 0.01, 0.02))
            box.apply_translation((0.03, 0.0, 0.0))
            path = root / f"finger_{index}.stl"
            box.export(path)
            part_paths.append(path)
        cls.parts = [
            {"mesh": str(part_paths[0]), "pose": [0.0, 0.025, 0.0, 1.0, 0.0, 0.0, 0.0],
             "opening": [0.0, 0.02, 0.0]},
            {"mesh": str(part_paths[1]), "pose": [0.0, -0.025, 0.0, 1.0, 0.0, 0.0, 0.0],
             "opening": [0.0, -0.02, 0.0]},
        ]
        cls.gripper = Gripper(cls.parts, 1.0)
        cls.rgb = np.full((cls.HEIGHT, cls.WIDTH, 3), (30, 50, 70), dtype=np.uint8)
        cls.rgb[24:58, 20:74] = (205, 105, 55)
        cls.rgb[30:44, 34:55] = (240, 210, 90)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._temporary.cleanup()

    def _request(self, **changes: Any) -> GraspPreviewNode.Request:
        values: dict[str, Any] = {
            "body": "left",
            "arm": "left_arm",
            "image": "robot/left/obs/3/cam_left_wrist.jpg",
        }
        values.update(changes)
        return GraspPreviewNode.Request(**values)

    def test_request_takes_exactly_one_of_target_or_pose_and_validates_the_pose(self) -> None:
        target = self._request(target="red cup")
        self.assertEqual(target.target, "red cup")
        self.assertIsNone(target.pose)
        supplied = self._request(pose=_pose(0.5))
        self.assertIsNone(supplied.target)
        self.assertEqual(len(supplied.pose or []), 7)
        for bad in (
            {},
            {"target": "red cup", "pose": _pose(0.5)},
            {"target": "   "},
            {"pose": [0.0, 0.0, 0.5, 1.0]},
            {"pose": [0.0, 0.0, 0.5, 0.0, 0.0, 0.0, 0.0]},
            {"pose": [0.0, float("nan"), 0.5, 1.0, 0.0, 0.0, 0.0]},
        ):
            with self.subTest(values=bad), self.assertRaises(ValidationError):
                self._request(**bad)

    def _preview_once(self, z: float, *, pose: list[float] | None = None,
                      depth_value: float | None = None) -> tuple[str, Image.Image]:
        request = self._request(pose=pose or _pose(z))
        depth = np.full((self.HEIGHT, self.WIDTH), 1.0 if depth_value is None else depth_value, np.float32)
        cloud = _point_cloud(depth, self.INTRINSICS)
        measured = np.isfinite(depth) & (depth > 0)
        return _pose_preview(
            request,
            "Pose preview",
            self.rgb,
            depth,
            cloud,
            measured,
            self.INTRINSICS,
            np.eye(4),
            self.gripper,
        )

    def test_visible_clear_pose_is_drawn_with_no_collision_along_the_approach(self) -> None:
        text, image = self._preview_once(0.5)
        self.assertEqual(image.size, (self.WIDTH, self.HEIGHT))
        self.assertIn("0 sampled points are hit", text)
        self.assertIn("no collision is seen", text)
        self.assertIn("blue ghost", text)
        self.assertIn("yellow arrow", text)
        self.assertTrue(np.any(np.asarray(image) != self.rgb))
        # The arrow ends in a yellow dot at the projected grasp point (the image centre for this pose).
        red, green, blue = np.asarray(image)[self.HEIGHT // 2, self.WIDTH // 2]
        self.assertGreater(int(red), 200)
        self.assertGreater(int(green), 170)
        self.assertLess(int(blue), 120)

    def test_depth_in_front_of_the_gripper_is_reported_as_a_collision(self) -> None:
        text, image = self._preview_once(0.5, depth_value=0.53)
        self.assertRegex(text, r"Depth check: [1-9][0-9]* sampled points")
        self.assertIn("would run into something the depth shows", text)
        self.assertEqual(image.size, (self.WIDTH, self.HEIGHT))

    def test_pose_outside_the_image_is_reported_as_not_visible(self) -> None:
        text, image = self._preview_once(-0.5)
        self.assertIn("No part of the open gripper projects inside this wrist camera image", text)
        self.assertEqual(image.size, (self.WIDTH, self.HEIGHT))

    async def test_pose_mode_skips_model_services_in_the_full_request_path(self) -> None:
        class NeverCalled:
            async def infer(self, payload: dict[str, Any]) -> dict[str, Any]:
                raise AssertionError("a supplied-pose preview must not call SAM3 or GraspNet")

        with tempfile.TemporaryDirectory() as directory:
            session = Path(directory)
            folder = session / "robot" / "left"
            tick = folder / "obs" / "3"
            tick.mkdir(parents=True)
            image_path, depth_path = tick / "cam_left_wrist.jpg", tick / "cam_left_wrist_depth.npz"
            Image.fromarray(self.rgb).save(image_path)
            depth = np.full((self.HEIGHT, self.WIDTH), 1.0, np.float32)
            np.savez_compressed(depth_path, depth=depth)
            write_json(
                folder / "body.json",
                {
                    "base_pose": None,
                    "arms": {"left_arm": "test arm"},
                    "cameras": {"cam_left_wrist": "on the wrist of left_arm"},
                    "actions": {},
                    "grippers": {"left_arm": self.parts},
                },
            )
            write_json(
                tick / "state.json",
                {"tick": 3, "arms": {"left_arm": {
                    "joint_positions": [0.0] * 6,
                    "ee_pose": _pose(-0.5),
                    "gripper": 1.0,
                }}},
            )
            write_json(
                tick / "observation.json",
                {
                    "tick": 3,
                    "cameras": {"cam_left_wrist": {
                        "image": image_path.relative_to(session).as_posix(),
                        "depth": depth_path.relative_to(session).as_posix(),
                        "intrinsics": self.INTRINSICS.tolist(),
                        "extrinsics": np.eye(4).tolist(),
                    }},
                    "extra": {},
                },
            )
            request = self._request(pose=_pose(0.5))

            class Context:
                session_dir = session

            text, preview = await _preview(Context(), request, NeverCalled(), NeverCalled())  # type: ignore[arg-type]
            self.assertIn("Pose preview of", text)
            self.assertIn("0 sampled points are hit", text)
            assert preview is not None
            self.assertEqual(preview.size, (self.WIDTH, self.HEIGHT))


if __name__ == "__main__":
    unittest.main()
