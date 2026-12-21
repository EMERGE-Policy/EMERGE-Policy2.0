"""Exercise competing surfaces, occlusion and contact followed by a lift in a calibrated side view."""

from __future__ import annotations

import os
import shutil
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import numpy as np
from PIL import Image

from robot.base.protocol.actions import Action, Status
from robot.base.protocol.fileio import read_json, write_json
from robot.base.protocol.paths import body_dir, body_path, observation_path, robot_dir, state_path

from emerge.nodes.before_after.node import _Contact, _Pair, _compare


class SceneTest(unittest.TestCase):
    """The side camera maps body +Z upwards, with 800 pixels per metre at the target."""

    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.folder = body_dir(robot_dir(self.root), "table")
        write_json(body_path(self.folder), {"arms": {"arm": "X5"}, "actions": {}})
        self.output = self.root / "comparison.png"
        self.contacts: dict[tuple[str, str, str], _Contact] = {}

    def _record(
        self, tick: int, hand: tuple[int, int], block: tuple[int, int], *,
        other: int | None = None, duplicate: bool = False, cover: int = 0, opening: float = 0.4,
        finger: bool = False, neighbour: int | None = None,
    ) -> list[float]:
        """Place a 24-pixel square, an optional larger distractor and two optional finger masks."""
        rgb = np.full((240, 320, 3), 50, np.uint8)
        depth = np.full((240, 320), 0.68, np.float32)
        for x, y in [block, (184, 157)] if duplicate else [block]:
            rgb[y-12:y+12, x-12:x+12] = (230, 108, 52)
            rgb[y-8:y-3, x-8:x] = 255
            depth[y-12:y+12, x-12:x+12] = 0.60
        if other is not None:
            rgb[68:98, other-17:other+17] = (60, 180, 95)
            depth[68:98, other-17:other+17] = 0.57
        if cover:
            x, y = block
            for a in (x-12, x+12-cover):
                rgb[y-15:y+15, a:a+cover] = (120, 145, 180)
                depth[y-15:y+15, a:a+cover] = 0.54
        if finger:
            x, y = hand
            rgb[y-3:y+3, x-3:x+3] = (120, 145, 180)
            depth[y-3:y+3, x-3:x+3] = 0.54
        if neighbour is not None:
            rgb[108:132, neighbour-12:neighbour+12] = (50, 180, 90)
            depth[108:132, neighbour-12:neighbour+12] = 0.60
        Image.fromarray(rgb).save(self.root / f"{tick}.jpg", quality=98)
        np.savez(self.root / f"{tick}.npz", depth=depth)
        camera = {
            "image": f"{tick}.jpg", "depth": f"{tick}.npz",
            "intrinsics": [[480, 0, 160], [0, 480, 120], [0, 0, 1]],
            "extrinsics": [[1, 0, 0, 0], [0, 0, 1, -0.6], [0, -1, 0, 0.6], [0, 0, 0, 1]],
        }
        write_json(observation_path(self.folder, tick), {"tick": tick, "cameras": {"side": camera}})
        pose = [(hand[0] - 160) / 800, 0, 0.6 + (120 - hand[1]) / 800, 1, 0, 0, 0]
        state = {"ee_pose": pose, "gripper": opening}
        write_json(state_path(self.folder, tick), {"tick": tick, "arms": {"arm": state}})
        return pose

    def _run_pair(
        self, pose: list[float], first: int = 0, closing: bool = True, *, release: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        parameters: dict[str, Any] = {"pose": pose}
        if closing:
            parameters["gripper"] = 1 if release else 0
        action = Action(f"a{first}", "run", "move_ee", parameters, status=Status.COMPLETED,
                        node="pick", before_tick=first, after_tick=first + 1)
        text, data = _compare(self.root, _Pair("table", "arm", action), self.output, self.contacts)
        if directory := os.environ.get("EMERGE_DEMO_DIR"):
            folder = Path(directory) / "scenes"
            folder.mkdir(parents=True, exist_ok=True)
            name = f"{self._testMethodName[5:]}_{first}"
            write_json(folder / f"{name}.json", {"text": text, "data": data})
            if self.output.is_file():
                shutil.copyfile(self.output, folder / f"{name}.png")
        return text, data

    def test_target_alone(self) -> None:
        self._record(0, (136, 120), (136, 120))
        pose = self._record(1, (184, 120), (184, 120))
        self.assertIn("foreground shift (+48, +0)", self._run_pair(pose)[0])

    def test_opposite_distractor(self) -> None:
        self._record(0, (136, 120), (136, 120), other=183)
        pose = self._record(1, (184, 120), (184, 120), other=137)
        self.assertIn("foreground shift (+48, +0)", self._run_pair(pose)[0])

    def test_stationary_target(self) -> None:
        self._record(0, (136, 120), (136, 120), other=183)
        pose = self._record(1, (184, 120), (136, 120), other=137)
        self.assertNotIn("foreground shift", self._run_pair(pose)[0])

    def test_repeated_texture(self) -> None:
        self._record(0, (136, 120), (136, 120))
        pose = self._record(1, (184, 120), (184, 120), duplicate=True)
        self.assertNotIn("foreground shift", self._run_pair(pose)[0])

    def test_finger_occlusion(self) -> None:
        self._record(0, (136, 120), (136, 120))
        pose = self._record(1, (184, 120), (184, 120), cover=10)
        self.assertNotIn("foreground shift", self._run_pair(pose)[0])

    def test_lift_then_slip(self) -> None:
        self._record(0, (136, 120), (136, 120), opening=1)
        pose = self._record(1, (136, 120), (136, 120))
        self.assertEqual(self._run_pair(pose)[1]["grip"], "possible contact")
        pose = self._record(2, (136, 88), (136, 88))
        held = self._run_pair(pose, 1, False)[1]["lift"]
        self.assertEqual(held, {"phase": "lift", "status": "follows", "residual_cm": 0.0,
                                "reference_tick": 1, "rise_cm": 4.0})
        pose = self._record(3, (136, 56), (136, 120))
        lost = self._run_pair(pose, 2, False)[1]["lift"]
        self.assertEqual(lost, {"phase": "after lift", "status": "possible slip or missed grasp",
                                "residual_cm": 8.0, "reference_tick": 1, "rise_cm": 8.0})
        self.assertFalse(self.contacts)

    def test_contact_without_lifted_object(self) -> None:
        self._record(0, (136, 120), (136, 120))
        pose = self._record(1, (136, 88), (136, 120))
        data = self._run_pair(pose)[1]
        self.assertEqual(data["grip"], "possible contact")
        self.assertEqual(data["lift"], {"phase": "lift", "status": "possible slip or missed grasp",
                                        "residual_cm": 4.0, "reference_tick": 0, "rise_cm": 4.0})

    def test_occluded_lift(self) -> None:
        self._record(0, (136, 120), (136, 120))
        pose = self._record(1, (136, 88), (136, 88), cover=10)
        self.assertEqual(self._run_pair(pose)[1]["lift"], {"phase": "lift", "status": "uncertain",
                                                         "reference_tick": 0, "rise_cm": 4.0})

    def test_gap_after_close(self) -> None:
        self._record(0, (136, 120), (136, 120))
        pose = self._record(1, (136, 120), (136, 120))
        self._run_pair(pose)
        self._record(2, (136, 120), (136, 120))
        pose = self._record(3, (136, 88), (136, 88))
        self.assertNotIn("lift", self._run_pair(pose, 2, False)[1])

    def test_repeated_source(self) -> None:
        self._record(0, (136, 120), (136, 120), duplicate=True)
        pose = self._record(1, (184, 120), (184, 120))
        self.assertNotIn("foreground shift", self._run_pair(pose)[0])

    def test_drop_while_holding_still(self) -> None:
        self._record(0, (136, 120), (136, 120))
        pose = self._record(1, (136, 88), (136, 88))
        self.assertEqual(self._run_pair(pose)[1]["lift"]["status"], "follows")
        pose = self._record(2, (136, 88), (136, 120))
        lost = self._run_pair(pose, 1, False)[1]["lift"]
        self.assertEqual(lost["residual_cm"], 4.0)
        self.assertEqual(lost["status"], "possible slip or missed grasp")

    def test_missing_lift_observation(self) -> None:
        self._record(0, (136, 120), (136, 120))
        pose = self._record(1, (136, 88), (136, 88))
        observation_path(self.folder, 1).unlink()
        text, data = self._run_pair(pose)
        self.assertIn("Missing observation", text)
        self.assertEqual(data["lift"]["status"], "uncertain")
        self.assertFalse(self.contacts)

    def _steps(
        self, heights: list[int], object_heights: list[int], *, close_again: bool = False,
    ) -> list[dict[str, Any]]:
        """Close at tick 1, then move the hand and object to prescribed heights in millimetres."""
        self._record(0, (136, 120), (136, 120), opening=1)
        self._run_pair(self._record(1, (136, 120), (136, 120)))
        messages = []
        for first, (hand, obj) in enumerate(zip(heights, object_heights, strict=True), 1):
            pose = self._record(first + 1, (136, 120 - round(0.8 * hand)), (136, 120 - round(0.8 * obj)))
            messages.append(self._run_pair(pose, first, close_again)[1])
        return messages

    def test_incremental_miss(self) -> None:
        steps = self._steps([10, 20, 30, 40], [0, 0, 0, 0])
        self.assertNotIn("lift", steps[0])
        for cm, data in enumerate(steps[1:], 2):
            self.assertEqual(data["lift"]["status"], "possible slip or missed grasp")
            self.assertEqual(data["lift"]["residual_cm"], cm)
            self.assertEqual(data["lift"]["reference_tick"], 1)

    def test_incremental_follow(self) -> None:
        steps = self._steps([10, 20, 30, 40], [10, 20, 30, 40])
        self.assertNotIn("lift", steps[0])
        for data in steps[1:]:
            self.assertEqual(data["lift"]["status"], "follows")
            self.assertEqual(data["lift"]["residual_cm"], 0)
            self.assertEqual(data["distance_cm"], 1)

    def test_repeated_close_preserves_reference(self) -> None:
        steps = self._steps([10, 20], [0, 0], close_again=True)
        self.assertEqual(steps[-1]["lift"]["residual_cm"], 2)

    def test_bobbing_below_threshold(self) -> None:
        steps = self._steps([10, 0, 10, 0, 10], [0] * 5)
        self.assertTrue(all("lift" not in data for data in steps))

    def test_release_between_steps(self) -> None:
        self._steps([10], [0])
        pose = self._record(3, (136, 112), (136, 120), opening=1)
        self._run_pair(pose, 2, release=True)
        pose = self._record(4, (136, 88), (136, 120), opening=1)
        self.assertNotIn("lift", self._run_pair(pose, 3, False)[1])

    def test_gradual_slip(self) -> None:
        steps = self._steps([20, 30, 40], [20, 20, 20])
        self.assertEqual([m["lift"]["residual_cm"] for m in steps], [0, 1, 2])
        self.assertEqual(steps[-1]["lift"]["status"], "possible slip or missed grasp")

    def test_off_centre_target(self) -> None:
        self._record(0, (120, 120), (136, 120))
        pose = self._record(1, (168, 120), (184, 120))
        self.assertIn("foreground shift (+48, +0)", self._run_pair(pose)[0])

    def test_centre_covered_by_finger(self) -> None:
        self._record(0, (136, 120), (136, 120), finger=True)
        pose = self._record(1, (184, 120), (184, 120))
        self.assertIn("foreground shift (+48, +0)", self._run_pair(pose)[0])

    def test_touching_same_depth(self) -> None:
        self._record(0, (136, 120), (136, 120), neighbour=112)
        pose = self._record(1, (184, 120), (184, 120), neighbour=112)
        self.assertIn("foreground shift (+48, +0)", self._run_pair(pose)[0])

    def test_ambiguous_neighbours(self) -> None:
        self._record(0, (136, 120), (152, 120), neighbour=120)
        pose = self._record(1, (168, 120), (184, 120), neighbour=120)
        self.assertNotIn("foreground shift", self._run_pair(pose)[0])

    def test_second_view_after_occlusion(self) -> None:
        self._record(0, (136, 120), (136, 120))
        self._record(1, (136, 88), (136, 88), cover=10)
        pose = self._record(2, (136, 88), (136, 88))
        for tick in (0, 1):
            path = observation_path(self.folder, tick)
            observation = read_json(path)
            assert observation is not None
            source = observation["cameras"]["side"]
            visible = dict(source, image="2.jpg", depth="2.npz") if tick else source
            observation["cameras"] = {"blocked": source, "visible": visible}
            write_json(path, observation)
        text, data = self._run_pair(pose)
        self.assertIn("visible near gripper", text)
        self.assertEqual(data["lift"]["status"], "follows")

    def test_missing_contact_reference(self) -> None:
        self._steps([10], [10])
        observation_path(self.folder, 1).unlink()
        pose = self._record(3, (136, 104), (136, 104))
        text, data = self._run_pair(pose, 2, False)
        self.assertIn("foreground shift (+0, -8)", text)
        self.assertEqual(data["lift"]["status"], "uncertain")
        self.assertNotIn("residual_cm", data["lift"])
