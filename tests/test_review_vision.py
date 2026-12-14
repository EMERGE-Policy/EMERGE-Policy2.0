"""Exercise the action review's local measurements with known geometry and on-disk RGB-D observations."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import numpy as np
from PIL import Image

from emerge.nodes.action_review.vision import compare_views


class ReviewVisionTest(unittest.TestCase):
    """A coloured patch below the grasp point, viewed at 500 pixels per metre at the gripper."""

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.before = {"tick": 3, "arms": {"left": {"ee_pose": [-0.05, 0, 1, 1, 0, 0, 0]}}}
        self.after = {"tick": 9, "arms": {"left": {"ee_pose": [0.05, 0, 1, 1, 0, 0, 0]}}}
        self.first = self.camera(3, 295)
        self.last = self.camera(9, 345)
        self.robot = Mock()
        observations = {3: {"cameras": {"head": self.first}}, 9: {"cameras": {"head": self.last}}}
        self.robot.read_observation.side_effect = observations.get

    def camera(self, tick: int, center: int) -> dict[str, Any]:
        image = self.folder / f"{tick}.jpg"
        depth = self.folder / f"{tick}.npz"
        rgb = np.full((360, 640, 3), 210, dtype=np.uint8)
        distances = np.full((360, 640), 1.2, dtype=np.float32)
        rgb[199:225, center - 14:center + 14] = (180, 25, 35)
        distances[199:225, center - 14:center + 14] = 0.95
        Image.fromarray(rgb).save(image, quality=95)
        np.savez(depth, depth=distances)
        return {
            "intrinsics": [[500, 0, 320], [0, 500, 180], [0, 0, 1]],
            "extrinsics": np.eye(4).tolist(), "image": str(image), "depth": str(depth),
        }

    def compare(self) -> tuple[str, Image.Image | None]:
        return compare_views(self.robot, "left", self.before, self.after, "Action review")

    def test_matching_motion(self) -> None:
        note, image = self.compare()
        self.assertIn("EE (+50, +0) px", note)
        self.assertRegex(note, r"Foreground ~\(\+50, [+-]0\) px")
        self.assertIsNotNone(image)
        self.assertGreaterEqual(image.width, 1280)
        self.assertGreater(image.height, 360)
        self.assertEqual(self.robot.read_observation.call_count, 2)

    def test_overlapping_patch_moves_without_gripper(self) -> None:
        self.after["arms"] = self.before["arms"]
        self.camera(9, 305)
        note, _ = self.compare()
        self.assertIn("EE (+0, +0) px", note)
        self.assertIn("Foreground ~(+10,", note)

    def test_finger_core_and_distant_changes_ignored(self) -> None:
        self.camera(9, 295)
        with Image.open(self.last["image"]) as source:
            rgb = np.array(source)
        with np.load(self.last["depth"]) as archive:
            depth = archive["depth"]
        for x in (10, 295):
            rgb[176:184, x - 4:x + 4] = 0
            depth[176:184, x - 4:x + 4] = 0.8
        Image.fromarray(rgb).save(self.last["image"], quality=95)
        np.savez(self.last["depth"], depth=depth)
        note, _ = self.compare()
        self.assertIn("depth change 0.0%", note)
        self.assertNotIn("Foreground", note)

    def test_moving_camera(self) -> None:
        self.last["extrinsics"][0][3] = 0.1
        note, image = self.compare()
        self.assertIsNotNone(image)
        self.assertIn("geometry changed", note)
        self.assertNotIn("Foreground", note)

    def test_missing_or_invalid_depth(self) -> None:
        np.savez(self.last["depth"], depth=np.full((360, 640), np.nan))
        self.assertIn("insufficient valid depth", self.compare()[0])
        Path(self.last["depth"]).unlink()
        self.assertIn("unreadable depth", self.compare()[0])
        self.last["depth"] = None
        self.assertIn("no paired depth", self.compare()[0])

    def test_missing_image_or_observation(self) -> None:
        Path(self.last["image"]).unlink()
        self.assertIsNone(self.compare()[1])
        self.robot.read_observation.side_effect = None
        self.robot.read_observation.return_value = None
        self.assertIsNone(self.compare()[1])
