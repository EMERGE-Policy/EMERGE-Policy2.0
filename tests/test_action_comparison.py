"""Exercise the registered comparison tool using archived, calibrated observations."""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from PIL import Image

from emerge.agent.state import TurnContext
from emerge.tools_library import robot as robot_tools
from robot import RobotClient
from robot.base.errors import RobotError
from robot.base.protocol.fileio import write_json
from robot.base.protocol.paths import body_dir, body_path, depth_path, image_path, robot_dir, state_path
from robot.base.protocol.snapshots import ArmState, Camera, Observation, Snapshot, State, publish


class ActionComparisonTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.folder = body_dir(robot_dir(self.root), "arm")
        write_json(body_path(self.folder), {"arms": {"hand": "parallel"}, "actions": {}, "cameras": {"head": "RGB-D"}})
        self.client = RobotClient(self.root, "arm")
        self.ctx = TurnContext.create(self.root, deps=SimpleNamespace(session_dir=self.root, node_id="review"))
        self.before = self.frame(2, .2, .4, .5, 0.)

    def frame(self, tick: int, z: float, jaw: float, depth: float, cam_z: float, name: str = "head") -> Path:
        image = image_path(self.folder, tick, name)
        image.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (24, 24), (tick, 90, 90)).save(image)
        dep = depth_path(self.folder, tick, name)
        np.savez_compressed(dep, depth=np.full((24, 24), depth, dtype=np.float32))
        extr = np.eye(4)
        extr[2, 3] = cam_z
        cam = Camera(str(image.relative_to(self.root)), str(dep.relative_to(self.root)),
                     [[90, 0, 12], [0, 90, 12], [0, 0, 1]], extr.tolist())
        state = State(tick, {"hand": ArmState([], [0, 0, z, 1, 0, 0, 0], jaw)})
        publish(self.folder, Snapshot(state, Observation(tick, {name: cam})))
        return image

    def test_target_motion_uses_each_camera_mount(self) -> None:
        after = self.frame(4, .3, .4, .55, .05)
        self.frame(5, .9, 1., 1.9, 0.)  # A newer state must not leak into the comparison.
        motion = self.client.compare_action([self.before, after], "hand", [[12, 12]] * 2)["motion"]
        self.assertEqual(motion["lift_evidence"], "target_followed")
        np.testing.assert_allclose(motion["ee_delta_m"], [0, 0, .1])
        np.testing.assert_allclose(motion["target_delta_m"], [0, 0, .1], atol=1e-6)

    def test_stationary_target_after_lift(self) -> None:
        after = self.frame(6, .3, .4, .45, .05)
        motion = self.client.compare_action([self.before, after], "hand", [[12, 12]] * 2)["motion"]
        self.assertEqual(motion["lift_evidence"], "target_stayed")

    def test_missing_target_depth_and_disagreement(self) -> None:
        for i, (depth, expected) in enumerate([(np.nan, "insufficient_target_depth"), (0., "insufficient_target_depth"),
                                                (.8, "insufficient")]):
            with self.subTest(depth=depth):
                after = self.frame(10+i, .3, .3, depth, 0.)
                motion = self.client.compare_action([self.before, after], "hand", [[12, 12]] * 2)["motion"]
                self.assertEqual(motion["lift_evidence"], expected)

    def test_only_measured_aperture_or_short_travel(self) -> None:
        cases = [(.3, .02, "near_closed_after_lift"), (.3, .4, "partial_opening_after_lift"),
                 (.3, 1., "insufficient"), (.21, .02, "insufficient")]
        for i, (z, jaw, expected) in enumerate(cases):
            with self.subTest(z=z, jaw=jaw):
                after = self.frame(20+i, z, jaw, .6, 0.)
                motion = self.client.compare_action([self.before, after], "hand")["motion"]
                self.assertIsNone(motion["target_delta_m"])
                self.assertEqual(motion["lift_evidence"], expected)

    def test_registered_tool_preserves_sources_and_orders_images(self) -> None:
        tool = next(t for t in robot_tools.TOOLS if t.name == "compare_action")
        after = self.frame(30, .3, .45, .6, 0.)
        raw = self.before.read_bytes()
        result = asyncio.run(tool.invoke({"body": "arm", "images": [str(p.relative_to(self.root))
                                       for p in [self.before, after]]}, self.ctx))
        self.assertFalse(result.is_error, result.content)
        data = json.loads(result.content)
        self.assertIsNone(data["motion"])
        self.assertTrue((self.root / data["comparison_image"]).is_file())
        self.assertTrue(result.images)
        self.assertEqual(self.before.read_bytes(), raw)

    def test_release_review_keeps_all_observations_and_bounds_the_grid(self) -> None:
        tool = next(t for t in robot_tools.TOOLS if t.name == "compare_action")
        images = [self.frame(t, .3, .4, .6, 0.) for t in range(30, 55)]
        Image.new("RGB", (1024, 768)).save(images[0])
        args = {"body": "arm", "images": [str(p.relative_to(self.root)) for p in images], "check_release": True}
        r = asyncio.run(tool.invoke(args, self.ctx))
        self.assertFalse(r.is_error, r.content)
        data = json.loads(r.content)
        self.assertIn("unsupported", data["release_review"])
        with Image.open(self.root / data["comparison_image"]) as grid:
            # Five columns, each sized by the largest tile after resizing, with four gutters.
            self.assertEqual(grid.width, 5 * 384 + 4 * 8)
        self.assertTrue(asyncio.run(tool.invoke(dict(args, check_release=False), self.ctx)).is_error)
        with self.assertRaises(RobotError):
            self.client.compare_action(images + [images[-1]], check_release=True)

    def test_reject_unrelated_images_and_missing_state(self) -> None:
        after = self.frame(3, .3, .5, .6, 0.)
        other = self.frame(5, .3, .5, .6, 0., name="wrist")
        for paths in ([self.before], [after, self.before], [self.before, self.before], [self.before, other],
                      [self.root/"fake.jpg", after], [self.before]*13):
            with self.subTest(paths=paths), self.assertRaises(RobotError):
                self.client.compare_action(paths)
        with self.assertRaises(RobotError):
            self.client.compare_action([self.before, after], target_pixels=[[1, 2], [1, 2]])
        state_path(self.folder, 3).unlink()
        with self.assertRaises(RobotError):
            self.client.compare_action([self.before, after], "hand")
