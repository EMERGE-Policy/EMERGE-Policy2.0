"""Exercise action records with the simulation clock, writer and clients, replacing only the driver.

`run_example` creates an RGB-D recording of two actions from different nodes sharing an execution.
The left arm moves a block 12 cm in one tick. The right arm needs three ticks, so both actions
must refer to the snapshots at ticks 0 and 3, even though neither node holds its arm.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

import numpy as np

from robot.base.client import RobotClient
from robot.base.protocol.actions import Action
from robot.base.protocol.manifest import Body, Manifest
from robot.base.protocol.paths import history_path
from robot.base.simulation import ActionSpec, RobotDriver
from robot.base.simulation.loop import _Simulation


def _driver() -> Mock:
    """Two synthetic snapshots from a fixed camera looking at a block on a table."""
    driver = Mock(spec=RobotDriver)
    body = Body("left", ("left_arm", "right_arm"), ("cam_head",))
    driver.manifest.return_value = Manifest({body.name: body})
    driver.arms.return_value = dict.fromkeys(body.arms, "ARX X5 arm")
    driver.gripper.return_value = []
    driver.cameras.return_value = {"cam_head": "fixed, above the table"}
    driver.actions.return_value = {"move_ee": ActionSpec("Move the gripper.", ("pose",)), "stay": ActionSpec("Wait.")}
    driver.get_intrinsics.return_value = np.array([[600, 0, 320], [0, 600, 200], [0, 0, 1]])
    driver.get_extrinsics.return_value = np.eye(4)
    images, depths = [], []
    for x in (260, 380):
        rgb = np.full((400, 640, 3), (200, 202, 204), dtype=np.uint8)
        depth = np.full((400, 640), 0.68, dtype=np.float32)
        rgb[197:252, x-27:x+28] = (234, 107, 29)
        depth[197:252, x-27:x+28] = 0.60
        images.append({"cam_head": rgb})
        depths.append({"cam_head": depth})
    driver.get_images.side_effect = images
    driver.get_depths.side_effect = depths
    driver.get_extra.return_value = {}
    driver.get_joint_positions.return_value = [0.0] * 6
    other_pose = [0.2, 0.1, 0.6, 1, 0, 0, 0]
    driver.get_ee_pose.side_effect = [[-0.06, 0, 0.6, 1, 0, 0, 0], other_pose, [0.06, 0, 0.6, 1, 0, 0, 0], other_pose]
    driver.get_gripper.side_effect = [1.0, 1.0, 0.4, 1.0]
    driver.get_score.return_value = 0
    driver.get_steps.side_effect = [0, 3]
    driver.get_step_limit.return_value = None
    driver.get_end_reason.return_value = None
    driver.is_success.return_value = False
    driver.is_finished.side_effect = [False, False, False, True]
    driver.execute_action.side_effect = [{"left_arm": "Moved."}, {}, {"right_arm": "Waited."}]
    return driver


def run_example(session_dir: Path, run_id: str = "run-1") -> None:
    """Run one execution in a fresh conversation, leaving both snapshots and the action history."""
    simulation = _Simulation(_driver(), session_dir, poll_interval=0.01, jpeg_quality=95, save_scene=False, record=False)
    try:
        pick = RobotClient(session_dir, "left", run=run_id, node="pick")
        other = RobotClient(session_dir, "left", run=run_id, node="other")
        pick.send_action({"left_arm": {
            "action_type": "move_ee", "parameters": {"pose": [0.06, 0, 0.6, 1, 0, 0, 0], "gripper": 0},
        }})
        other.send_action({"right_arm": {"action_type": "stay", "parameters": {"steps": 3}}})
        simulation.run()
    finally:
        simulation.close()


class ActionTicksTest(unittest.TestCase):
    """The sender comes from the client, the snapshot ticks from the simulation."""

    def test_concurrent_actions_share_the_closing_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            run_example(Path(directory))
            robot = RobotClient(directory, "left")
            records = [json.loads(line) for line in history_path(robot.folder).read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(records), 2)
            self.assertEqual({r["arm"]: r["node"] for r in records}, {"left_arm": "pick", "right_arm": "other"})
            for record in records:
                self.assertEqual((record["run"], record["status"]), ("run-1", "completed"))
                self.assertEqual((record["before_tick"], record["after_tick"]), (0, 3))
                self.assertEqual(record, {"arm": record["arm"], **robot.read_action(record["arm"])})
            self.assertIsNone(robot.read_state(1))
            for tick, x in ((0, -0.06), (3, 0.06)):
                self.assertAlmostEqual(robot.read_state(tick)["arms"]["left_arm"]["ee_pose"][0], x)
                camera = robot.read_observation(tick)["cameras"]["cam_head"]
                self.assertTrue(Path(camera["image"]).is_file())
                self.assertTrue(Path(camera["depth"]).is_file())

    def test_pending_action_has_no_snapshot_pair_on_shutdown(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            simulation = _Simulation(_driver(), Path(directory), 0.01, 95, False, False)
            try:
                robot = RobotClient(directory, "left", run="run-2", node="late")
                robot.send_action({"left_arm": {"action_type": "stay"}})
            finally:
                simulation.close()
            record = json.loads(history_path(robot.folder).read_text(encoding="utf-8"))
            self.assertEqual((record["node"], record["status"]), ("late", "failed"))
            self.assertNotIn("before_tick", record)
            self.assertNotIn("after_tick", record)

    def test_record_without_sender_or_ticks_round_trips(self) -> None:
        record = {"id": "a", "run": "run-1", "action_type": "stay", "parameters": {}, "status": "completed"}
        self.assertEqual(Action.from_json(record).to_json(), record)
