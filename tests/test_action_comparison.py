from __future__ import annotations

import json
import math
import tempfile
import unittest
from pathlib import Path
from typing import Any, ClassVar

import numpy as np
from PIL import Image

from emerge.nodes.action_comparison.compare import (
    Comparison,
    ComparisonSettings,
    compare_snapshots,
    comparison_data,
    describe,
)
from emerge.nodes.action_comparison.draw import draw_comparison
from robot.base.protocol.frames import matrix_pose, pose_matrix


def _record(**changes: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "id": "action-1",
        "run": "run-1",
        "node": "robot_left",
        "arm": "left_arm",
        "action_type": "move_ee",
        "parameters": {},
        "status": "completed",
        "result": "Ran move_ee on left_arm.",
        "before_tick": 0,
        "after_tick": 4,
    }
    record.update(changes)
    return record


def _state(
    tick: int,
    pose: tuple[float, ...],
    gripper: float = 1.0,
    joints: tuple[float, ...] = (0.0,) * 6,
) -> dict[str, Any]:
    return {
        "tick": tick,
        "arms": {
            "left_arm": {
                "joint_positions": list(joints),
                "ee_pose": list(pose),
                "gripper": gripper,
            }
        },
    }


def _observation(tick: int, cameras: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"tick": tick, "cameras": cameras or {}, "extra": {}}


def _one(
    before: dict[str, Any],
    after: dict[str, Any],
    record: dict[str, Any],
    settings: ComparisonSettings | None = None,
    cameras: dict[str, str] | None = None,
) -> Comparison:
    return compare_snapshots(
        "left",
        [record],
        _state(0, tuple(before["pose"]), before.get("gripper", 1.0), tuple(before.get("joints", (0.0,) * 6))),
        _state(4, tuple(after["pose"]), after.get("gripper", 1.0), tuple(after.get("joints", (0.0,) * 6))),
        _observation(0),
        _observation(4),
        {"cameras": cameras or {}},
        settings or ComparisonSettings(),
    )


class ArmComparisonTests(unittest.TestCase):
    def test_move_ee_motion_turn_and_pose_reach(self) -> None:
        half = math.sqrt(0.5)
        after = (0.05, 0.03, 0.81, half, 0.0, 0.0, half)
        comparison = _one(
            {"pose": (0.0, 0.0, 0.8, 1.0, 0.0, 0.0, 0.0)},
            {"pose": after},
            _record(parameters={"pose": list(after)}),
        )
        arm = comparison.arms[0]
        self.assertAlmostEqual(arm.moved_cm, math.sqrt(0.05**2 + 0.03**2 + 0.01**2) * 100, places=3)
        self.assertAlmostEqual(arm.turned_deg, 90.0, places=3)
        self.assertEqual(arm.target_kind, "pose")
        self.assertAlmostEqual(arm.position_error_cm, 0.0, places=3)
        self.assertAlmostEqual(arm.orientation_error_deg, 0.0, places=3)
        self.assertTrue(arm.reached)
        self.assertEqual(arm.grasp_hint, "not_tested")
        text = describe(comparison)
        self.assertIn("Pose-target error 0.00 cm and 0.00 deg: reached within 0.5 cm / 1 deg.", text)
        self.assertIn("moved 5.92 cm", text)
        self.assertIn("turned 90.00 deg", text)
        data = comparison_data(comparison)
        json.dumps(data)
        self.assertEqual(data["arms"][0]["turned_deg"], 90.0)
        self.assertEqual(data["before_tick"], 0)

    def test_missing_target_is_not_reached_and_quaternion_sign_is_the_same_pose(self) -> None:
        before = (0.0, 0.0, 0.8, 1.0, 0.0, 0.0, 0.0)
        comparison = _one(
            {"pose": before},
            {"pose": before},
            _record(action_type="move_ee", parameters={"pose": [0.1, 0.0, 0.8, 1.0, 0.0, 0.0, 0.0]},
                    status="failed", result="Failed: no path"),
            cameras={},
        )
        arm = comparison.arms[0]
        self.assertAlmostEqual(arm.position_error_cm, 10.0, places=3)
        self.assertFalse(arm.reached)
        self.assertIn("not reached", describe(comparison))
        self.assertIn("failed", describe(comparison))
        # q and -q are the same rotation, so the shortest turn between them is zero.
        half = math.sqrt(0.5)
        one = (0.0, 0.0, 0.8, half, 0.0, 0.0, half)
        opposite = (0.0, 0.0, 0.8, -half, 0.0, 0.0, -half)
        arm = _one({"pose": one}, {"pose": opposite}, _record(parameters={"pose": list(opposite)})).arms[0]
        self.assertAlmostEqual(arm.turned_deg, 0.0, places=3)
        self.assertTrue(arm.reached)

    def test_all_twelve_ego_targets_are_derived_from_the_before_pose(self) -> None:
        specifications = {
            "ego_move_forward": ("cm", 0, 1),
            "ego_move_backward": ("cm", 0, -1),
            "ego_move_left": ("cm", 1, 1),
            "ego_move_right": ("cm", 1, -1),
            "ego_move_up": ("cm", 2, 1),
            "ego_move_down": ("cm", 2, -1),
            "ego_turn_left": ("degrees", 2, 1),
            "ego_turn_right": ("degrees", 2, -1),
            "ego_tilt_up": ("degrees", 1, -1),
            "ego_tilt_down": ("degrees", 1, 1),
            "ego_twist_left": ("degrees", 0, -1),
            "ego_twist_right": ("degrees", 0, 1),
        }
        before = (0.2, -0.1, 0.7, math.cos(math.radians(22.5)), 0.0, 0.0, math.sin(math.radians(22.5)))
        matrix = pose_matrix(before)
        for action_name, (parameter, axis, way) in specifications.items():
            amount = 7.5 if parameter == "cm" else 20.0
            target = matrix.copy()
            if parameter == "cm":
                target[:3, 3] += matrix[:3, axis] * way * amount / 100
            else:
                angle = math.radians(way * amount)
                cross = np.array(
                    [
                        [0.0, 0.0, 0.0],
                        [0.0, 0.0, 0.0],
                        [0.0, 0.0, 0.0],
                    ]
                )
                vectors = (
                    ([0, 0, 0], [0, 0, -1], [0, 1, 0]),
                    ([0, 0, 1], [0, 0, 0], [-1, 0, 0]),
                    ([0, -1, 0], [1, 0, 0], [0, 0, 0]),
                )
                cross[:] = vectors[axis]
                local = np.eye(3) + math.sin(angle) * cross + (1 - math.cos(angle)) * (cross @ cross)
                target[:3, :3] = matrix[:3, :3] @ local
            after = tuple(matrix_pose(target))
            with self.subTest(action=action_name):
                record = _record(
                    id=f"action-{action_name}",
                    action_type=action_name,
                    parameters={parameter: amount},
                )
                arm = _one({"pose": before}, {"pose": after}, record).arms[0]
                self.assertEqual(arm.target_kind, "pose")
                self.assertTrue(arm.reached)
                self.assertAlmostEqual(arm.position_error_cm, 0.0, places=3)
                self.assertAlmostEqual(arm.orientation_error_deg, 0.0, places=3)
                if parameter == "cm":
                    self.assertAlmostEqual(arm.moved_cm, amount, places=3)
                    self.assertAlmostEqual(arm.turned_deg, 0.0, places=3)
                    expected = matrix[:3, axis] * way * amount
                    np.testing.assert_allclose(np.array(arm.moved_vector_cm), expected, atol=1e-3)
                else:
                    self.assertAlmostEqual(arm.moved_cm, 0.0, places=3)
                    self.assertAlmostEqual(arm.turned_deg, amount, places=3)

    def test_move_joints_go_home_and_stay(self) -> None:
        target = (0.1, -0.2, 0.3, 0.0, 0.0, 0.0)
        pose = (0.0, 0.0, 0.8, 1.0, 0.0, 0.0, 0.0)
        record = _record(action_type="move_joints", parameters={"joints": list(target)})
        arm = _one({"pose": pose, "joints": (0.0,) * 6}, {"pose": pose, "joints": target}, record).arms[0]
        self.assertEqual(arm.target_kind, "joints")
        self.assertTrue(arm.reached)
        self.assertAlmostEqual(arm.joint_error_deg, 0.0, places=3)
        wrong = target[:-1] + (math.radians(2.0),)
        arm = _one({"pose": pose, "joints": (0.0,) * 6}, {"pose": pose, "joints": wrong}, record).arms[0]
        self.assertFalse(arm.reached)
        self.assertAlmostEqual(arm.joint_error_deg, 2.0, places=3)
        home = _one(
            {"pose": pose, "joints": (0.2,) * 6},
            {"pose": pose, "joints": (0.0,) * 6},
            _record(action_type="go_home"),
        ).arms[0]
        self.assertEqual(home.target_kind, "joints")
        self.assertTrue(home.reached)
        self.assertEqual(home.gripper_target, 1.0)
        stay = _one({"pose": pose}, {"pose": pose}, _record(action_type="stay", parameters={"steps": 3})).arms[0]
        self.assertIsNone(stay.target_kind)
        self.assertIsNone(stay.reached)
        # Only the action types the driver defines use these parameters; a stray one on `stay` means nothing.
        extra = _record(action_type="stay", parameters={"pose": list(pose), "joints": [0.0] * 6, "gripper": 0.0})
        stray = _one({"pose": pose}, {"pose": pose}, extra).arms[0]
        self.assertIsNone(stray.target_kind)
        self.assertIsNone(stray.gripper_target)
        self.assertEqual(stray.grasp_hint, "not_tested")

    def test_closing_gripper_reports_empty_or_probably_holding(self) -> None:
        pose = (0.0, 0.0, 0.8, 1.0, 0.0, 0.0, 0.0)
        close = _record(action_type="set_gripper", parameters={"gripper": 0.0})
        empty = _one({"pose": pose, "gripper": 1.0}, {"pose": pose, "gripper": 0.19}, close).arms[0]
        self.assertEqual(empty.grasp_hint, "empty")
        self.assertEqual(empty.target_kind, "gripper")
        self.assertIsNone(empty.reached)
        text = describe(
            _one({"pose": pose, "gripper": 1.0}, {"pose": pose, "gripper": 0.19}, close)
        )
        self.assertIn("closed on nothing (empty)", text)
        holding = _one({"pose": pose, "gripper": 1.0}, {"pose": pose, "gripper": 0.42}, close).arms[0]
        self.assertEqual(holding.grasp_hint, "holding")
        self.assertIn("likely holding or touching it (not empty)", describe(
            _one({"pose": pose, "gripper": 1.0}, {"pose": pose, "gripper": 0.42}, close)
        ))
        opened = _one(
            {"pose": pose, "gripper": 0.19},
            {"pose": pose, "gripper": 1.0},
            _record(action_type="set_gripper", parameters={"gripper": 1.0}),
        ).arms[0]
        self.assertEqual(opened.grasp_hint, "not_tested")
        tight = _one(
            {"pose": pose, "gripper": 1.0},
            {"pose": pose, "gripper": 0.28},
            close,
            settings=ComparisonSettings(empty_gripper_max=0.3),
        ).arms[0]
        self.assertEqual(tight.grasp_hint, "empty")
        move_and_close = _record(parameters={"pose": [0.02, 0.0, 0.8, 1.0, 0.0, 0.0, 0.0], "gripper": 0.0})
        arm = _one(
            {"pose": pose, "gripper": 1.0},
            {"pose": (0.02, 0.0, 0.8, 1.0, 0.0, 0.0, 0.0), "gripper": 0.4},
            move_and_close,
        ).arms[0]
        self.assertEqual(arm.target_kind, "pose")
        self.assertTrue(arm.reached)
        self.assertEqual(arm.grasp_hint, "holding")

    def test_failed_or_unchanged_close_is_not_called_holding(self) -> None:
        pose = (0.0, 0.0, 0.8, 1.0, 0.0, 0.0, 0.0)
        close = _record(action_type="move_ee", parameters={"pose": list(pose), "gripper": 0.0})
        failed = _one({"pose": pose, "gripper": 1.0}, {"pose": pose, "gripper": 1.0},
                      {**close, "status": "failed", "result": "Failed: no path"}).arms[0]
        self.assertEqual(failed.grasp_hint, "not_tested")
        self.assertNotIn("likely holding", describe(_one(
            {"pose": pose, "gripper": 1.0}, {"pose": pose, "gripper": 1.0},
            {**close, "status": "failed", "result": "Failed: no path"},
        )))
        # Even a completed action whose reading did not move cannot be attributed to fingers stopping on an object.
        unchanged = _one({"pose": pose, "gripper": 1.0}, {"pose": pose, "gripper": 1.0}, close).arms[0]
        self.assertEqual(unchanged.grasp_hint, "not_tested")


class SceneComparisonTests(unittest.TestCase):
    WIDTH, HEIGHT = 180, 140
    INTRINSICS: ClassVar[list[list[float]]] = [[200.0, 0.0, 90.0], [0.0, 200.0, 70.0], [0.0, 0.0, 1.0]]

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.background = np.full((self.HEIGHT, self.WIDTH, 3), (20, 40, 70), dtype=np.float32)
        noise = np.random.default_rng(7).integers(-4, 5, (self.HEIGHT, self.WIDTH, 1))
        self.background = np.clip(self.background + noise, 0, 255).astype(np.uint8)

    def panel(
        self,
        name: str,
        block_x: int,
        *,
        depth: bool = True,
        extrinsics: list[list[float]] | None = None,
    ) -> dict[str, Any]:
        rgb = self.background.copy()
        rgb[55:75, block_x:block_x + 20] = (230, 80, 60)
        rgb[59:62, block_x + 4:block_x + 7] = (255, 255, 200)
        rgb[67:71, block_x + 6:block_x + 14] = (40, 120, 255)
        image_path = self.root / f"{name}.jpg"
        Image.fromarray(rgb).save(image_path, quality=95)
        entry: dict[str, Any] = {
            "image": str(image_path),
            "depth": None,
            "intrinsics": self.INTRINSICS,
            "extrinsics": extrinsics or np.eye(4).tolist(),
        }
        if depth:
            values = np.ones((self.HEIGHT, self.WIDTH), dtype=np.float32)
            values[55:75, block_x:block_x + 20] = 0.8
            depth_path = self.root / f"{name}.npz"
            np.savez_compressed(depth_path, depth=values)
            entry["depth"] = str(depth_path)
        return entry

    def comparison(
        self,
        before: dict[str, Any],
        after: dict[str, Any],
        descriptions: dict[str, str],
    ) -> tuple[Comparison, dict[str, Any], dict[str, Any]]:
        before_observation = _observation(0, {"cam_head": before})
        after_observation = _observation(4, {"cam_head": after})
        pose = (0.0, 0.0, 0.8, 1.0, 0.0, 0.0, 0.0)
        comparison = compare_snapshots(
            "left",
            [_record(action_type="stay", parameters={"steps": 1})],
            _state(0, pose),
            _state(4, pose),
            before_observation,
            after_observation,
            {"cameras": descriptions},
        )
        return comparison, before_observation, after_observation

    def test_fixed_rgbd_view_detects_the_moved_block_and_estimates_its_shift(self) -> None:
        comparison, before, after = self.comparison(
            self.panel("before", 55),
            self.panel("after", 67),
            {"cam_head": "fixed, above and behind the table"},
        )
        scene = comparison.scene
        self.assertEqual(scene.camera, "cam_head")
        self.assertEqual(scene.kind, "depth")
        self.assertGreater(scene.changed_pixels, 100)
        assert scene.box is not None
        # JPEG ringing at the object's edge can add one changed pixel around the depth-change rectangle.
        for actual, expected in zip(scene.box, (55, 55, 87, 75)):
            self.assertLessEqual(abs(actual - expected), 1)
        self.assertIsNotNone(scene.displacement_cm)
        self.assertAlmostEqual(scene.displacement_cm, 4.8, delta=0.3)
        self.assertGreater(scene.displacement_vector_cm[0], 4.5)
        self.assertAlmostEqual(scene.displacement_vector_cm[2], 0.0, places=2)
        text = describe(comparison)
        self.assertIn("Optical flow on disappeared depth surfaces", text)
        self.assertIn("not object recognition", text)
        image = draw_comparison(comparison, before, after, text)
        self.assertGreaterEqual(image.width, 900)
        self.assertGreater(image.height, 300)
        output = self.root / "comparison.png"
        image.save(output)
        with Image.open(output) as opened:
            self.assertEqual(opened.format, "PNG")
            self.assertEqual(opened.size, image.size)

    def test_no_change_is_reported_without_claiming_that_nothing_moved(self) -> None:
        comparison, _, _ = self.comparison(
            self.panel("same-before", 55),
            self.panel("same-after", 55),
            {"cam_head": "fixed"},
        )
        self.assertEqual(comparison.scene.kind, "depth")
        self.assertEqual(comparison.scene.changed_pixels, 0)
        self.assertIsNone(comparison.scene.displacement_cm)
        self.assertIn("none detected above", describe(comparison))
        self.assertIn("does not prove that nothing moved", describe(comparison))

    def test_depthless_camera_reports_rgb_change_but_no_metric_shift(self) -> None:
        comparison, _, _ = self.comparison(
            self.panel("rgb-before", 55, depth=False),
            self.panel("rgb-after", 67, depth=False),
            {"cam_head": "fixed"},
        )
        self.assertEqual(comparison.scene.kind, "image")
        self.assertGreater(comparison.scene.changed_pixels, 100)
        self.assertIsNone(comparison.scene.displacement_cm)
        self.assertIn("no metric displacement", describe(comparison))

    def test_rgb_change_on_valid_depth_is_not_discarded(self) -> None:
        before = self.panel("valid-depth-before", 55)
        after = self.panel("valid-depth-after", 55)
        with Image.open(after["image"]) as image:
            recolored = 255 - np.asarray(image.convert("RGB"))
        Image.fromarray(recolored).save(after["image"], quality=95)
        comparison, _, _ = self.comparison(before, after, {"cam_head": "fixed"})
        self.assertEqual(comparison.scene.kind, "depth")
        self.assertGreater(comparison.scene.changed_pixels, self.WIDTH * self.HEIGHT // 2)
        self.assertIsNotNone(comparison.scene.box)
        self.assertIsNone(comparison.scene.displacement_cm)
        self.assertIsNone(comparison.scene.displacement_vector_cm)
        self.assertIn("changed", describe(comparison))

    def test_moving_wrist_camera_is_not_used_for_same_pixel_diff(self) -> None:
        moved = np.eye(4)
        moved[0, 3] = 0.05
        before = self.panel("wrist-before", 55)
        after = self.panel("wrist-after", 55, extrinsics=moved.tolist())
        before_observation = _observation(0, {"cam_wrist": before})
        after_observation = _observation(4, {"cam_wrist": after})
        pose = (0.0, 0.0, 0.8, 1.0, 0.0, 0.0, 0.0)
        comparison = compare_snapshots(
            "left",
            [_record(action_type="stay")],
            _state(0, pose),
            _state(4, pose),
            before_observation,
            after_observation,
            {"cameras": {"cam_wrist": "on the wrist of left_arm"}},
        )
        self.assertEqual(comparison.scene.kind, "unavailable")
        self.assertIn("moved or changed its optics", comparison.scene.note)
        self.assertIn("not compared", describe(comparison))
        image = draw_comparison(comparison, before_observation, after_observation, describe(comparison))
        self.assertGreaterEqual(image.width, 900)


if __name__ == "__main__":
    unittest.main()
