"""Numerical checks for the read-only gripper projection, without a simulator or a model."""

from __future__ import annotations

import json
import unittest
from typing import Any

import numpy as np

from robot.base.client.grasp_preview import project_grasp


class GraspPreviewGeometryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.target = np.eye(4)
        self.target[:3, 3] = [0, 0, 1]
        self.k = [[200, 0, 160], [0, 200, 120], [0, 0, 1]]
        self.extrinsics = np.eye(4)
        self.depth = np.full((240, 320), 1.2)

    def preview(self, jaw_width: float = 0.08, finger_length: float = 0.06, tolerance: float = 0.01) -> dict[str, Any]:
        return project_grasp(self.target, self.k, self.extrinsics, self.depth, jaw_width, finger_length, tolerance)

    def test_center_and_finger_separation(self) -> None:
        result = self.preview()
        self.assertEqual(result["center"]["pixel"], [160.0, 120.0])
        tips = [s["points"][-1] for s in result["segments"] if s["part"] == "finger"]
        np.testing.assert_allclose(tips, [[160, 112], [160, 128]])
        self.assertEqual(result["center"]["visibility"], "visible")

    def test_camera_to_body_transform(self) -> None:
        self.extrinsics[:3, 3] = [0.2, -0.1, 0.3]
        self.target[:3, 3] = [0.3, 0.1, 1.3]
        np.testing.assert_allclose(self.preview()["center"]["pixel"], [180, 160])

    def test_camera_rotation(self) -> None:
        self.extrinsics[:3, :3] = [[0, -1, 0], [1, 0, 0], [0, 0, 1]]
        self.target[:3, 3] = [0.1, 0.2, 1.0]
        np.testing.assert_allclose(self.preview()["center"]["pixel"], [200, 100])

    def test_target_rotation(self) -> None:
        self.target[:3, :3] = [[0, -1, 0], [1, 0, 0], [0, 0, 1]]
        tips = [s["points"][-1] for s in self.preview()["segments"] if s["part"] == "finger"]
        np.testing.assert_allclose(tips, [[168, 120], [152, 120]])

    def test_opening_and_finger_length(self) -> None:
        segments = self.preview(jaw_width=0.12, finger_length=0.10)["segments"]
        fingers = [segment["points"] for segment in segments if segment["part"] == "finger"]
        np.testing.assert_allclose(fingers, [[[140, 108], [160, 108]], [[140, 132], [160, 132]]])
        approach = [segment["points"] for segment in segments if segment["part"] == "approach"]
        np.testing.assert_allclose(approach, [[[130, 120], [140, 120]],
                                              [[137, 117], [140, 120]], [[137, 123], [140, 120]]])

    def test_calibration_skew(self) -> None:
        self.k[0][1] = 50
        self.target[:3, 3] = [0.1, 0.2, 1.0]
        np.testing.assert_allclose(self.preview()["center"]["pixel"], [190, 160])

    def test_occlusion(self) -> None:
        self.depth[:] = 0.8
        result = self.preview()
        self.assertEqual(result["center"]["visibility"], "occluded")
        self.assertAlmostEqual(result["center"]["depth_delta"], 0.2)
        self.assertTrue(all(s["visibility"] == "occluded" for s in result["segments"]))

    def test_depth_boundary(self) -> None:
        self.depth[:, :150] = 0.8
        states = {s["visibility"] for s in self.preview()["segments"] if s["part"] == "finger"}
        self.assertEqual(states, {"visible", "occluded"})

    def test_tolerance(self) -> None:
        self.depth[:] = 0.995
        self.assertEqual(self.preview()["center"]["visibility"], "visible")
        self.assertEqual(self.preview(tolerance=0)["center"]["visibility"], "occluded")

    def test_exact_tolerance_is_visible(self) -> None:
        self.target[2, 3] = 0.3
        self.depth[:] = 0.3
        result = self.preview(tolerance=0)
        self.assertEqual(result["center"]["depth_delta"], 0)
        planar = [segment for segment in result["segments"] if segment["part"] != "z_axis"]
        self.assertTrue(planar)
        self.assertTrue(all(segment["visibility"] == "visible" for segment in planar))

        self.target[2, 3] = 1
        self.depth[:] = 0.875
        self.assertEqual(self.preview(tolerance=0.125)["center"]["visibility"], "visible")
        self.assertEqual(self.preview(tolerance=0.124999)["center"]["visibility"], "occluded")

    def test_unknown_depth(self) -> None:
        for invalid in (np.nan, np.inf, 0, -1):
            with self.subTest(invalid=invalid):
                self.depth[:] = invalid
                result = self.preview()
                self.assertEqual(result["center"]["visibility"], "unknown")
                self.assertIsNone(result["center"]["observed_depth"])
                self.assertTrue(all(segment["visibility"] == "unknown" for segment in result["segments"]))
                json.dumps(result, allow_nan=False)

    def test_out_of_view(self) -> None:
        for position in ([0, 0, -1], [20, 0, 1]):
            with self.subTest(position=position):
                self.target[:3, 3] = position
                result = self.preview()
                self.assertEqual(result["segments"], [])
                self.assertEqual(result["center"]["visibility"], "out_of_view")
                self.assertIsNone(result["center"]["pixel"])

    def test_partial_view(self) -> None:
        self.target[:3, 3] = [0.79, 0, 1]
        result = self.preview()
        self.assertTrue(result["segments"])
        for segment in result["segments"]:
            for u, v in segment["points"]:
                self.assertTrue(0 <= u <= 319 and 0 <= v <= 239)

    def test_invalid_dimensions(self) -> None:
        for kwargs in ({"jaw_width": 0}, {"jaw_width": -0.1}, {"jaw_width": np.nan},
                       {"finger_length": np.inf}, {"tolerance": -1}, {"tolerance": np.nan}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.preview(**kwargs)

    def test_visible_section_with_both_endpoints_outside(self) -> None:
        self.target[0, 3] = 2
        self.depth[:, 158] = 0.8
        result = self.preview(finger_length=200)
        self.assertEqual(result["center"]["visibility"], "out_of_view")
        lower_finger = [segment for segment in result["segments"]
                        if segment["part"] == "finger" and segment["points"][0][1] == 128]
        self.assertEqual([segment["visibility"] for segment in lower_finger], ["visible", "occluded", "visible"])
        np.testing.assert_allclose([lower_finger[0]["points"][0], lower_finger[-1]["points"][-1]],
                                   [[0, 128], [319, 128]])
        np.testing.assert_allclose(lower_finger[1]["points"], [[157.5, 128], [158.5, 128]], atol=0.5)

    def test_near_plane_and_perspective_depth(self) -> None:
        self.target[:3, :3] = [[0, 0, -1], [0, 1, 0], [1, 0, 0]]
        self.target[2, 3] = 0.25
        self.depth[:] = 0.16
        segments = self.preview(finger_length=0.5, tolerance=0)["segments"]
        lower_finger = [segment for segment in segments
                        if segment["part"] == "finger" and segment["points"][0][1] >= 150]
        self.assertEqual([segment["visibility"] for segment in lower_finger], ["visible", "occluded"])
        # The y = 0.04 m finger goes from behind the camera to z = 0.25 m; at z = 0.16 m it projects to row 170.
        np.testing.assert_allclose(lower_finger[0]["points"], [[160, 239], [160, 170]], atol=0.5)
        np.testing.assert_allclose(lower_finger[1]["points"][-1], [160, 152])

    def test_invalid_depth_shape(self) -> None:
        for depth in (np.zeros(10), np.zeros((0, 3)), np.zeros((3, 3, 1))):
            with self.subTest(shape=depth.shape), self.assertRaisesRegex(ValueError, "depth.*two-dimensional"):
                self.depth = depth
                self.preview()

    def test_invalid_camera_parameters(self) -> None:
        self.k[0][0] = np.nan
        with self.assertRaisesRegex(ValueError, "intrinsics"):
            self.preview()
        self.k[0][0] = 200
        self.extrinsics[2, 2] = 0
        with self.assertRaisesRegex(ValueError, "extrinsics.*invertible"):
            self.preview()

    def test_nonfinite_projection_is_rejected(self) -> None:
        self.target[0, 3] = np.finfo(float).max
        with self.assertRaisesRegex(ValueError, "finite range"):
            self.preview()


if __name__ == "__main__":
    unittest.main()
