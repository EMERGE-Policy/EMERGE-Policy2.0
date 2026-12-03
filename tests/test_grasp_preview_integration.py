"""Exercise the robot agent's real toolset on immutable, synthetic RGB-D snapshots."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import numpy as np
from PIL import Image

from emerge.agent.state import TurnContext
from emerge.config import AgentConfig
from emerge.nodes.robot_agent.agent import RobotAgent
from robot import RobotClient, RobotError
from robot.base.protocol.actions import ActionFile, Arm, Holder
from robot.base.protocol.fileio import read_json, write_json
from robot.base.protocol.paths import action_path, depth_path, image_path, observation_path
from robot.base.protocol.snapshots import Camera, Observation, Snapshot, State, publish

if TYPE_CHECKING:
    from emerge.agent.tool import ToolResult


class GraspPreviewIntegrationTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.body = self.root / "robot" / "left"
        write_json(self.body / "body.json", {"base_pose": None, "arms": {"arm": "one arm"},
                                             "cameras": {"head": "camera"}, "actions": {}})
        self.action = action_path(self.body)
        write_json(self.action, ActionFile({"arm": Arm(holder=Holder(run="run", node="another"))}).to_json())
        node = SimpleNamespace(session_dir=self.root, node_id="grasp_test", run_id="run",
                               artifacts_dir=self.root / "artifacts",
                               config=SimpleNamespace(memory_md="memory/MEMORY.md", agent=AgentConfig()),
                               get_model_client=lambda: None, emitter=None)
        self.agent = RobotAgent(node)
        self.ctx = TurnContext.create(self.root, deps=self.agent.deps, run_id=node.run_id)
        self.pose = [0, 0, 1, 1, 0, 0, 0]
        self.old_image = self.snapshot(1, 1.2)
        observation = self.call("read_observation", body="left")
        self.assertFalse(observation.is_error, observation.content)
        self.old_path = json.loads(observation.content)["cameras"]["head"]["image"]
        self.new_image = self.snapshot(2, 0.8, focal=160, camera_x=0.1)
        self.client = RobotClient(self.root, "left")

    def snapshot(self, tick: int, depth: float | None, *, focal: float = 200, camera_x: float = 0) -> Path:
        image = image_path(self.body, tick, "head")
        image.parent.mkdir(parents=True)
        Image.new("RGB", (320, 240), "#36404b").save(image)
        depth_file = depth_path(self.body, tick, "head")
        if depth is not None:
            np.savez_compressed(depth_file, depth=np.full((240, 320), depth, dtype=np.float32))
        extrinsics = np.eye(4)
        extrinsics[0, 3] = camera_x
        camera = Camera(image.relative_to(self.root).as_posix(),
                        depth_file.relative_to(self.root).as_posix() if depth is not None else None,
                        [[focal, 0, 160], [0, focal, 120], [0, 0, 1]], extrinsics.tolist())
        publish(self.body, Snapshot(State(tick, {}), Observation(tick, {"head": camera})))
        return image

    def call(self, name: str, **kwargs: Any) -> ToolResult:
        tool = self.agent.loop.tools.get(name)
        assert tool is not None, name
        return asyncio.run(tool.invoke(kwargs, self.ctx))

    def test_historical_image_and_locate_pixels(self) -> None:
        old = self.client.grasp_preview(self.old_image, self.pose, 0.08, 0.06)
        new = self.client.grasp_preview(self.new_image, self.pose, 0.08, 0.06)
        self.assertEqual(old["center"]["visibility"], "visible")
        np.testing.assert_allclose(old["center"]["pixel"], [160, 120], atol=1e-10)
        self.assertEqual(new["center"]["visibility"], "occluded")
        np.testing.assert_allclose(new["center"]["pixel"], [144, 120], atol=1e-10)
        located = self.client.locate_pixels(self.old_image, [[160, 120]])
        self.assertEqual(located["camera"], "head")
        np.testing.assert_allclose(located["points"][0]["point"], [0, 0, 1.2], atol=1e-7, rtol=0)
        self.assertAlmostEqual(located["points"][0]["depth"], 1.2)
        np.testing.assert_allclose(located["points"][0]["depth_around"], [1.2, 1.2], atol=1e-7, rtol=0)

    def test_calibration_skew_roundtrip(self) -> None:
        path = observation_path(self.body, 1)
        observation = read_json(path)
        observation["cameras"]["head"]["intrinsics"][0][1] = 50
        write_json(path, observation)
        pixel = [180, 160]
        point = self.client.locate_pixels(self.old_image, [pixel])["points"][0]["point"]
        np.testing.assert_allclose(point, [0.06, 0.24, 1.2], rtol=0, atol=1e-7)
        result = self.client.grasp_preview(self.old_image, [*point, 1, 0, 0, 0], 0.08, 0.06)
        np.testing.assert_allclose(result["center"]["pixel"], pixel, rtol=0, atol=1e-9)
        self.assertEqual(result["center"]["visibility"], "visible")

    def test_refuses_non_snapshot_and_no_depth(self) -> None:
        for path in (self.root / "unknown.jpg", self.root / "robot" / "right" / "obs" / "1" / "head.jpg"):
            with self.subTest(path=path), self.assertRaisesRegex(RobotError, "not a camera image"):
                self.client.grasp_preview(path, self.pose, 0.08, 0.06)
        no_depth = self.snapshot(3, None)
        with self.assertRaisesRegex(RobotError, "measures no depth"):
            self.client.grasp_preview(no_depth, self.pose, 0.08, 0.06)

    def test_refuses_depth_from_another_snapshot(self) -> None:
        path = observation_path(self.body, 1)
        observation = read_json(path)
        observation["cameras"]["head"]["depth"] = depth_path(self.body, 2, "head").relative_to(self.root).as_posix()
        write_json(path, observation)
        with self.assertRaisesRegex(RobotError, "does not belong to this snapshot"):
            self.client.grasp_preview(self.old_image, self.pose, 0.08, 0.06)

    def test_refuses_rgb_depth_size_mismatch(self) -> None:
        np.savez(depth_path(self.body, 1, "head"), depth=np.ones((50, 50)))
        with self.assertRaisesRegex(RobotError, "does not match the RGB image size"):
            self.client.grasp_preview(self.old_image, self.pose, 0.08, 0.06)

    def test_invalid_pose(self) -> None:
        poses = (
            [0, 0, 1], [0, 0, 1, 0, 0, 0, 0], [0, 0, 1, 1e-15, 0, 0, 0],
            [0, 0, np.nan, 1, 0, 0, 0], [np.inf, 0, 1, 1, 0, 0, 0],
        )
        for pose in poses:
            with self.subTest(pose=pose), self.assertRaisesRegex(RobotError, "pose"):
                self.client.grasp_preview(self.old_image, pose, 0.08, 0.06)
        for field, value in (("pose", poses[-1]), ("jaw_width", np.inf), ("finger_length", 0), ("tolerance", -0.01)):
            with self.subTest(field=field):
                args = {"pose": self.pose, field: value}
                result = self.call("grasp_preview", body="left", image=self.old_path, **args)
                self.assertTrue(result.is_error, result.content)
                self.assertFalse(result.images)

    def test_scaled_quaternion_preserves_projection(self) -> None:
        normal = self.client.grasp_preview(self.old_image, self.pose, 0.08, 0.06)
        large = self.client.grasp_preview(self.old_image, [0, 0, 1, 1e308, 0, 0, 0], 0.08, 0.06)
        self.assertEqual(normal, large)

    def test_registered_agent_tool_writes_new_png(self) -> None:
        tool = self.agent.loop.tools.get("grasp_preview")
        self.assertIsNotNone(tool)
        self.assertFalse(tool.needs_approval)
        source = self.old_image.read_bytes()
        action = self.action.read_bytes()
        result = self.call("grasp_preview", body="left", image=self.old_path, pose=self.pose)
        self.assertFalse(result.is_error, result.content)
        report = json.loads(result.content)
        json.dumps(report, allow_nan=False)
        self.assertEqual(report["center"]["visibility"], "visible")
        self.assertTrue(report["segments"])
        self.assertEqual(result.images, [report["preview_image"]])
        output = self.root / result.images[0]
        self.assertEqual(output.parent, self.root / "images" / "grasp_test")
        with Image.open(output) as image:
            self.assertEqual(image.format, "PNG")
            image.load()
            self.assertEqual(image.width, 320)
            self.assertIn((0, 255, 255), {color for _, color in image.getcolors(image.width * image.height)})
        second = self.call("grasp_preview", body="left", image=self.old_path, pose=self.pose)
        self.assertFalse(second.is_error, second.content)
        self.assertNotEqual(result.images, second.images)
        self.assertEqual(self.old_image.read_bytes(), source)
        self.assertEqual(self.action.read_bytes(), action)

    def test_refuses_paths_outside_the_conversation(self) -> None:
        action = self.action.read_bytes()
        for body, image in (("left", "../outside.jpg"), ("../left", self.old_path)):
            with self.subTest(body=body, image=image):
                result = self.call("grasp_preview", body=body, image=image, pose=self.pose)
                self.assertTrue(result.is_error, result.content)
                self.assertFalse(result.images)
        self.assertEqual(self.action.read_bytes(), action)
        self.assertFalse((self.root / "images").exists())

    def test_refuses_symlinked_depth_and_output(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            outside = Path(temp)
            path = depth_path(self.body, 1, "head")
            actual = outside / path.name
            original = path.read_bytes()
            actual.write_bytes(original)
            path.unlink()
            path.symlink_to(actual)
            rejected = self.call("grasp_preview", body="left", image=self.old_path, pose=self.pose)
            self.assertTrue(rejected.is_error, rejected.content)
            path.unlink()
            path.write_bytes(original)
            (self.root / "images").symlink_to(outside, target_is_directory=True)
            rejected = self.call("grasp_preview", body="left", image=self.old_path, pose=self.pose)
            self.assertTrue(rejected.is_error, rejected.content)
            self.assertEqual(list(outside.iterdir()), [actual])


if __name__ == "__main__":
    unittest.main()
