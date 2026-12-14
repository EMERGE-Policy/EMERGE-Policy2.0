"""State-only checks of the action review, with poses in one body's frame."""

from __future__ import annotations

import json
import math
import unittest
from dataclasses import asdict
from typing import Any

from emerge.nodes.action_review.motion import compare_motion


def _arm(*pose: float, opening: float = 1.0) -> dict[str, Any]:
    """A measured arm at a given pose, by default at the origin facing +x."""
    return {"ee_pose": list(pose) if pose else [0, 0, 0, 1, 0, 0, 0], "gripper": opening,
            "joint_positions": [0.0] * 6}


def _action(kind: str, **parameters: Any) -> dict[str, Any]:
    """The fields of an action used in the comparison."""
    return {"action_type": kind, "parameters": parameters, "status": "completed"}


class TestMotion(unittest.TestCase):
    def test_move_ee_measures_residual_even_after_completion(self) -> None:
        half = math.radians(15)
        after = _arm(0.03, -0.04, 0, math.cos(half), 0, 0, math.sin(half), opening=0.32)
        action = _action("move_ee", pose=[0.03, -0.04, 0.01, 1, 0, 0, 0], gripper=0)
        motion = compare_motion(_arm(), after, action, "ARX X5 arm")
        self.assertEqual(motion.delta_cm, (3, -4, 0))
        self.assertAlmostEqual(motion.distance_cm, 5)
        self.assertAlmostEqual(motion.rotation_deg, 30)
        self.assertAlmostEqual(motion.position_error_cm, 1)
        self.assertAlmostEqual(motion.orientation_error_deg, 30)
        self.assertIn("possible contact", motion.summary())
        self.assertIn("goal error 1.00 cm", motion.caption())
        json.dumps(asdict(motion), allow_nan=False)

    def test_quaternion_sign_and_scale_do_not_change_orientation(self) -> None:
        start = _arm(0, 0, 0, 1, 0, 1, 0)
        end = _arm(0, 0, 0, -0.7, 0, -0.7, 0)
        motion = compare_motion(start, end, _action("stay"), "arm")
        self.assertAlmostEqual(motion.rotation_deg, 0)
        self.assertIsNone(motion.position_error_cm)

    def test_ego_slide_uses_gripper_axes(self) -> None:
        start = _arm(1, 2, 3, 1, 0, 0, 1)
        end = _arm(1, 1.95, 3, 1, 0, 0, 1)
        motion = compare_motion(start, end, _action("ego_move_backward", cm=5), "arm")
        self.assertAlmostEqual(motion.position_error_cm, 0)
        self.assertAlmostEqual(motion.orientation_error_deg, 0)

    def test_ego_turn_uses_signed_local_axis(self) -> None:
        for kind, rotation in (("ego_tilt_up", [1, 0, -1, 0]), ("ego_twist_right", [1, 1, 0, 0]),
                               ("ego_turn_left", [1, 0, 0, 1])):
            with self.subTest(kind=kind):
                motion = compare_motion(_arm(), _arm(0, 0, 0, *rotation), _action(kind, degrees=90), "arm")
                self.assertAlmostEqual(motion.rotation_deg, 90)
                self.assertAlmostEqual(motion.orientation_error_deg, 0)

    def test_joint_goal_is_not_a_cartesian_goal(self) -> None:
        action = _action("move_joints", joints=[0, 0, 0, -math.pi / 4, 0, 0])
        motion = compare_motion(_arm(), _arm(), action, "arm")
        self.assertAlmostEqual(motion.max_joint_error_deg, 45)
        self.assertIsNone(motion.position_error_cm)

    def test_only_explicit_x5_closure_is_interpreted(self) -> None:
        close = _action("set_gripper", gripper=0)
        for opening in (0.185, 0.20):
            motion = compare_motion(_arm(), _arm(opening=opening), close, "ARX X5 arm")
            self.assertEqual(motion.contact, "consistent with empty closure")
        for action in (_action("stay"), _action("set_gripper", gripper=0.35), {**close, "status": "failed"}):
            self.assertIsNone(compare_motion(_arm(), _arm(opening=0.35), action, "ARX X5 arm").contact)
        self.assertIsNone(compare_motion(_arm(), _arm(opening=0.35), close, "another arm").contact)

    def test_bad_goal_does_not_hide_measured_motion(self) -> None:
        for pose in (None, ["bad"], [0] * 7, [math.nan, 0, 0, 1, 0, 0, 0]):
            action = {**_action("move_ee", pose=pose), "status": "failed"}
            motion = compare_motion(_arm(), _arm(0, 0, 0.01, 0, 1, 0, 0), action, "arm")
            self.assertIsNone(motion.position_error_cm)
            self.assertAlmostEqual(motion.distance_cm, 1)
            self.assertAlmostEqual(motion.rotation_deg, 180)
