"""Regression checks for delayed action records, pose comparisons and grasp evidence."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from robot.base.protocol.actions import Action, Status
from robot.base.protocol.fileio import write_json
from robot.base.protocol.paths import body_dir, body_path, history_path, robot_dir, state_path

from emerge.nodes.before_after.node import _Pair, _compare, _motion, _new_pairs


class ComparisonTest(unittest.TestCase):
    def setUp(self) -> None:
        self.session = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = body_dir(robot_dir(self.session), "left")
        write_json(body_path(self.folder), {"arms": {"arm": "X5"}, "actions": {}})
        self.action = Action("a1", "run", "move_ee", {"pose": [0.04, 0.04, 0.6, 1, 0, 0, 0], "gripper": 0},
                             status=Status.COMPLETED, node="pick", before_tick=0, after_tick=7)
        self.output = self.session / "comparison.png"
        for tick, position, opening in [(0, [0, 0], 1.0), (7, [0.03, 0.04], 0.19)]:
            state = {"ee_pose": [*position, 0.6, 1, 0, 0, 0], "gripper": opening}
            write_json(state_path(self.folder, tick), {"tick": tick, "arms": {"arm": state}})

    def test_filtering_partial_append_and_multiple_endings(self) -> None:
        path = history_path(self.folder)
        record = {"arm": "arm", **self.action.to_json()}
        records = [dict(record, run="previous"), dict(record, node="other"), dict(record, status="running"),
                   dict(record, before_tick=None), record, dict(record, id="a2")]
        path.write_text("\n".join(map(json.dumps, records)), encoding="utf-8")
        offsets: dict[str, int] = {}
        pairs = _new_pairs(self.session, "run", {"pick"}, offsets)
        self.assertEqual([p.action.id for p in pairs], ["a1"])
        with path.open("a", encoding="utf-8") as stream:
            stream.write("\n" + json.dumps(dict(record, id="a3")) + "\n")
        pairs = _new_pairs(self.session, "run", {"pick"}, offsets)
        self.assertEqual([p.action.id for p in pairs], ["a2", "a3"])
        self.assertEqual(_new_pairs(self.session, "run", {"pick"}, offsets), [])

    def test_rotation_uses_shortest_arc_and_ignores_quaternion_sign(self) -> None:
        start = [0, 0, 0, 1, 0, 0, 0]
        self.assertEqual(_motion(start, [0, 0, 0, -1, 0, 0, 0]), (0, 0))
        self.assertAlmostEqual(_motion(start, [0, 0, 0, -1, 0, 0, 1])[1], 90.0)

    def test_measured_motion_and_target_error_without_observation(self) -> None:
        self.action.parameters["pose"][3:] = [0, 0, 0, 1]
        text, data = _compare(self.session, _Pair("left", "arm", self.action), self.output)
        self.assertEqual(data["distance_cm"], 5.0)
        self.assertEqual(data["target_error_cm"], 1.0)
        self.assertEqual(data["target_error_deg"], 180.0)
        self.assertEqual(data["grip"], "likely empty")
        self.assertIn("Missing observation", text)
        self.assertFalse(self.output.exists())

    def test_failed_or_nonclosing_motion_never_claims_a_grasp(self) -> None:
        for status, command in [(Status.FAILED, 0), (Status.COMPLETED, 1), (Status.COMPLETED, 0.4)]:
            with self.subTest(status=status, command=command):
                self.action.status = status
                self.action.parameters["gripper"] = command
                _, data = _compare(self.session, _Pair("left", "arm", self.action), self.output)
                self.assertEqual(data["grip"], "not assessed")

    def test_missing_snapshot_does_not_substitute_the_latest_state(self) -> None:
        self.action.after_tick = 8
        text, data = _compare(self.session, _Pair("left", "arm", self.action), self.output)
        self.assertIn("missing arm state", text)
        self.assertNotIn("distance_cm", data)
        self.assertFalse(self.output.exists())
