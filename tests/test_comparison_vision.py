"""Two calibrated synthetic views test the comparison with and without usable RGB-D evidence."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import numpy as np
from PIL import Image

from emerge.nodes.before_after.vision import compare_view


class ComparisonVisionTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.output = self.root / "comparison.png"
        self.start = [-0.06, 0, 0.6, 1, 0, 0, 0]
        self.end = [0.06, 0, 0.6, 1, 0, 0, 0]
        self.before = self._snapshot(3, 72)
        self.after = self._snapshot(18, 120)

    def _snapshot(self, tick: int, column: int) -> dict[str, Any]:
        """A textured block 8 cm in front of the table, at the projected gripper centre."""
        image = np.full((128, 192, 3), 50, dtype=np.uint8)
        depth = np.full((128, 192), 0.68, dtype=np.float32)
        image[52:76, column - 12:column + 12] = (230, 108, 52)
        image[56:61, column - 8:column] = (255, 255, 255)
        depth[52:76, column - 12:column + 12] = 0.60
        Image.fromarray(image).save(self.root / f"{tick}.jpg", quality=98)
        np.savez(self.root / f"{tick}.npz", depth=depth)
        camera = {
            "image": str(self.root / f"{tick}.jpg"), "depth": str(self.root / f"{tick}.npz"),
            "intrinsics": [[240, 0, 96], [0, 240, 64], [0, 0, 1]], "extrinsics": np.eye(4).tolist(),
        }
        return {"tick": tick, "cameras": {"head": camera}}

    def _compare(self) -> str:
        return compare_view(self.root, self.before, self.after, self.start, self.end, self.output)

    def test_foreground_displacement(self) -> None:
        summary = self._compare()
        self.assertIn("foreground shift (+48, +0) px", summary)
        self.assertIn("may include gripper", summary)
        with Image.open(self.output) as comparison:
            self.assertEqual(comparison.format, "PNG")
            self.assertGreater(comparison.width, comparison.height)

    def test_still_object_with_moving_gripper(self) -> None:
        self.after = self._snapshot(18, 72)
        summary = self._compare()
        self.assertIn("RGB 0.0%", summary)
        self.assertIn("depth 0.0%", summary)
        self.assertIn("no visible change", summary)
        self.assertNotIn("foreground shift", summary)

    def test_short_slide_with_overlapping_silhouettes(self) -> None:
        self.after = self._snapshot(18, 78)
        self.assertIn("foreground shift (+6, +0) px", self._compare())

    def test_camera_to_body_transform(self) -> None:
        for observation in (self.before, self.after):
            observation["cameras"]["head"]["extrinsics"] = [
                [0, -1, 0, 0.5], [1, 0, 0, 0.2], [0, 0, 1, 1], [0, 0, 0, 1],
            ]
        self.start[:3] = [0.5, 0.14, 1.6]
        self.end[:3] = [0.5, 0.26, 1.6]
        self.assertIn("foreground shift (+48, +0) px", self._compare())

    def test_depth_only_change_and_invalid_pixels(self) -> None:
        self.after = self._snapshot(18, 72)
        depth = np.full((128, 192), np.nan, dtype=np.float32)
        depth[55:65, 70:90] = 0.55
        depth[65:75, 70:90] = 0
        np.savez(self.root / "18.npz", depth=depth)
        summary = self._compare()
        self.assertIn("RGB 0.0%", summary)
        self.assertIn("depth 100.0% of valid", summary)
        self.assertNotIn("foreground shift", summary)

    def test_no_valid_depth(self) -> None:
        depth = self.root / "18.npz"
        for value in (np.full((128, 192), np.nan), np.ones((3, 4)), None):
            with self.subTest(shape=None if value is None else value.shape):
                if value is None:
                    depth.unlink()
                else:
                    np.savez(depth, depth=value)
                summary = self._compare()
                self.assertIn("depth unavailable", summary)
                self.assertNotIn("foreground shift", summary)
                self.assertTrue(self.output.is_file())

    def test_moving_camera_is_skipped(self) -> None:
        self.after["cameras"]["head"]["extrinsics"][0][3] = 0.12
        self.assertIn("No common fixed view", self._compare())
        self.assertFalse(self.output.exists())
        self.before["cameras"]["side"] = self._snapshot(3, 72)["cameras"]["head"]
        self.after["cameras"]["side"] = self._snapshot(18, 120)["cameras"]["head"]
        self.assertIn("side near gripper", self._compare())

    def test_behind_camera_or_out_of_view(self) -> None:
        for x, z in ((0, -1), (0, 0), (1, 0.6)):
            with self.subTest(x=x, z=z):
                self.end[0], self.end[2] = x, z
                self.assertIn("Object motion unknown", self._compare())
                self.assertFalse(self.output.exists())

    def test_missing_image(self) -> None:
        (self.root / "3.jpg").unlink()
        self.assertIn("Object motion unknown", self._compare())
        self.assertFalse(self.output.exists())
