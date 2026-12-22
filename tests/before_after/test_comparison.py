"""CPU regression checks for geometry, command attribution, RGB-D uncertainty and asynchronous delivery."""

from __future__ import annotations

import asyncio
import json
import math
import tempfile
import unittest
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image
from pydantic import ValidationError

from emerge.exceptions import NodeError
from emerge.graph.registry import NodeLocator, NodeRegistry
from emerge.graph.spec import graph_from_graph_spec, loads_graph_spec
from emerge.nodes import NODE_TYPES, BeforeAfterNode
from emerge.nodes.before_after.motion import Motion, measure
from emerge.nodes.before_after.node import compare, pending
from emerge.nodes.before_after.vision import View, track
from emerge.runtime.bus import Kind
from robot import RobotClient
from robot.base.protocol.paths import execution_path, observation_path, state_path
from tests.before_after.fixture import Pipe, ScriptedDriver, execute, start

_UNIT = [1, 0, 0, 0]


def motion(
    kind: str = "move_ee", start: list[float] = _UNIT, end: list[float] = _UNIT,
    status: str = "completed", opening: float = 0.19, empty: float | None = 0.2, **params: Any
) -> Motion:
    return measure(
        {"ee_pose": [0, 0, 0, *start], "gripper": 1, "joint_positions": [0, 0]},
        {"ee_pose": [0.03, 0.04, 0, *end], "gripper": opening, "joint_positions": [0, 0.1]},
        {"action_type": kind, "parameters": params, "status": status}, empty,
    )


class Geometry(unittest.TestCase):
    def test_centimetres(self) -> None:
        self.assertEqual(motion().delta_cm, (3, 4, 0))
        self.assertAlmostEqual(motion().distance_cm, 5)

    def test_quaternion_sign_and_scale(self) -> None:
        self.assertAlmostEqual(motion(start=[1, 2, 3, 4], end=[-2, -4, -6, -8]).angle_deg, 0)

    def test_half_turn(self) -> None:
        self.assertAlmostEqual(motion(end=[0, 0, 0, 1]).angle_deg, 180)

    def test_small_rotation(self) -> None:
        self.assertAlmostEqual(motion(end=[1, 0, 0, 1e-9]).angle_deg, math.degrees(2e-9), places=12)

    def test_goal_not_status(self) -> None:
        m = motion(pose=[0.06, 0.08, 0, 1, 0, 0, 1])
        self.assertAlmostEqual(m.position_error_cm, 5)
        self.assertAlmostEqual(m.rotation_error_deg, 90)

    def test_relative_translation_uses_gripper_frame(self) -> None:
        m = motion("ego_move_forward", start=[1, 0, 0, 1], cm=4)
        self.assertAlmostEqual(m.position_error_cm, 3)

    def test_relative_turn(self) -> None:
        m = motion("ego_turn_right", end=[1, 0, 0, -1], degrees=90)
        self.assertAlmostEqual(m.rotation_error_deg, 0)
        self.assertAlmostEqual(m.position_error_cm, 5)

    def test_joint_error(self) -> None:
        self.assertAlmostEqual(motion("move_joints", joints=[0, 0.3]).max_joint_error_deg, math.degrees(0.2))
        self.assertAlmostEqual(motion("go_home").max_joint_error_deg, math.degrees(0.1))

    def test_malformed_command_has_no_residual(self) -> None:
        for value in ([0] * 7, ["x"] * 7, [0, 0], None, [math.inf] * 7):
            with self.subTest(value=value):
                self.assertIsNone(motion(pose=value).position_error_cm)

    def test_commanded_close(self) -> None:
        self.assertEqual(motion("set_gripper", gripper=0, opening=0.2).close, "empty_like")
        self.assertEqual(motion(gripper=0, opening=0.5).close, "contact_possible")

    def test_ambiguity_band(self) -> None:
        for reading in (0.201, 0.22, 1):
            self.assertEqual(motion(gripper=0, opening=reading).close, "uncertain")

    def test_calibration_required(self) -> None:
        self.assertEqual(motion(gripper=0, empty=None).close, "uncertain")

    def test_failed_close(self) -> None:
        self.assertEqual(motion(gripper=0, status="failed").close, "uncertain")

    def test_holding_is_not_a_new_close(self) -> None:
        self.assertEqual(motion("stay", gripper=0).close, "not_requested")
        self.assertEqual(motion(gripper=0.4).close, "not_requested")
        self.assertEqual(motion().close, "not_requested")


def synthetic(
    shift: tuple[int, int], seed: int = 8, noise_mm: float = 0, blank: bool = False, missing: bool = False
) -> View:
    """Known translation on a textured plane with 2 mm per pixel and optional depth noise."""
    rng = np.random.default_rng(seed)
    y, x = np.indices((144, 192))
    rgb = np.full((*x.shape, 3), 110, np.uint8)
    if not blank:
        u, v = 64 + shift[0], 40 + shift[1]
        rgb[v:v+64, u:u+64] = rng.integers(15, 240, (64, 64, 3), dtype=np.uint8)
    depth = 0.8 + np.random.default_rng(seed + 100 + shift[0]).normal(0, noise_mm * 0.001, x.shape)
    xyz = np.stack(((x - 96) * 0.002, (y - 72) * 0.002, depth), axis=2)
    return View(rgb, (96, 72), None if missing else xyz, None if missing else np.ones(x.shape, bool))


class LocalEvidence(unittest.TestCase):
    def setUp(self) -> None:
        self.p = np.array([0.0, 0, 0.8])
        self.q = self.p + [0.04, 0.02, 0]
        self.a = synthetic((0, 0))

    def test_co_motion_3d(self) -> None:
        s, _ = track(self.a, synthetic((20, 10)), self.p, self.q)
        self.assertEqual(s.state, "co_moving")
        np.testing.assert_allclose(s.delta_cm, [4, 2, 0], atol=1e-6)

    def test_different_direction(self) -> None:
        s, _ = track(self.a, synthetic((-20, 10)), self.p, self.q)
        self.assertEqual(s.state, "moved")

    def test_static_surface_with_moving_hand(self) -> None:
        self.assertEqual(track(self.a, self.a, self.p, self.q)[0].state, "stationary")

    def test_no_depth_has_no_distance(self) -> None:
        s, points = track(self.a, synthetic((0, 0), missing=True), self.p, self.q)
        self.assertEqual(s.state, "unknown")
        self.assertIsNone(s.distance_cm)
        self.assertIsNone(points)

    def test_textureless(self) -> None:
        blank = synthetic((0, 0), blank=True)
        self.assertEqual(track(blank, blank, self.p, self.q)[0].state, "unknown")

    def test_invisible_target(self) -> None:
        self.assertEqual(track(self.a, self.a, self.p + 1, self.q)[0].state, "unknown")

    def test_no_match(self) -> None:
        self.assertEqual(track(self.a, synthetic((5, 3), seed=29), self.p, self.q)[0].state, "unknown")

    def test_depth_noise(self) -> None:
        s, _ = track(self.a, synthetic((20, 10), noise_mm=1.0), self.p, self.q)
        self.assertEqual(s.state, "co_moving")
        self.assertLess(abs(s.delta_cm[2]), 0.15)


class Integration(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.sim = start(self.folder, ScriptedDriver())
        self.addCleanup(self.sim.close)
        self.client = RobotClient(self.folder, "left", "run", "pick")

    def test_graph_registration(self) -> None:
        registry = NodeRegistry()
        for cls in NODE_TYPES:
            registry.register(cls, NodeLocator(origin="module", module=cls.__module__))
        graph = loads_graph_spec(Path(__file__).with_name("graph.json").read_text(encoding="utf-8"))
        self.assertIsNotNone(graph_from_graph_spec(graph, registry))
        with self.assertRaises(ValidationError):
            BeforeAfterNode.Params(body="left", empty_limit=-1)

    def test_initial_publication(self) -> None:
        self.assertEqual(pending(self.client, -1, "run"), (0, []))

    def test_skipped_ticks_and_overwrite(self) -> None:
        ids = [execute(self.sim, self.client, "stay", steps=count) for count in (3, 4, 9)]
        cursor, steps = pending(self.client, 0, "run")
        self.assertEqual([(s.before, s.after) for s in steps], [(0, 3), (3, 7), (7, 16)])
        self.assertEqual([s.action["id"] for s in steps], ids)
        self.assertEqual(pending(self.client, cursor, "run"), (16, []))
        self.assertEqual(pending(self.client, -1, "other"), (16, []))

    def test_simultaneous_arms_finish_together(self) -> None:
        other = RobotClient(self.folder, "right", "run", "other")
        other.send_action({"right_arm": {"action_type": "stay", "parameters": {"steps": 5}}})
        execute(self.sim, self.client, "stay", steps=1)
        for client, name in ((self.client, "pick"), (other, "other")):
            tick, steps = pending(client, -1, "run")
            self.assertEqual((tick, len(steps), steps[0].action["sender"]), (5, 1, name))
            self.assertEqual(steps[0].arm, client.body + "_arm")

    def test_driver_failure(self) -> None:
        execute(self.sim, self.client, "stay", reject=True)
        self.assertEqual(self.client.read_execution(1)["actions"]["left_arm"]["status"], "failed")

    def test_corrupt_chain(self) -> None:
        execute(self.sim, self.client, "stay")
        execution_path(self.client.folder, 1).write_text('{"before_tick":1}', encoding="utf-8")
        with self.assertRaises(NodeError):
            pending(self.client, 0, "run")

    def test_mixed_ticks_rejected(self) -> None:
        execute(self.sim, self.client, "stay")
        state_path(self.client.folder, 0).write_text('{"tick":88}', encoding="utf-8")
        with self.assertRaises(NodeError):
            compare(self.client, pending(self.client, 0, "run")[1][0], self.folder / "bad")

    def test_moving_camera_suppresses_visual_claim(self) -> None:
        execute(self.sim, self.client, "stay")
        for tick in (0, 1):
            image = self.folder / f"{tick}.jpg"
            Image.new("RGB", (180, 120)).save(image)
            ext = np.eye(4)
            ext[0, 3] = tick * 0.02
            cam = {"image": image.name, "intrinsics": np.eye(3).tolist(), "extrinsics": ext.tolist(), "depth": None}
            observation_path(self.client.folder, tick).write_text(
                json.dumps({"tick": tick, "cameras": {"wrist": cam}}), encoding="utf-8"
            )
        result = compare(self.client, pending(self.client, 0, "run")[1][0], self.folder / "wrist")
        self.assertEqual(result.surface.reason, "camera geometry changed")
        self.assertTrue((self.folder / "wrist" / "comparison.png").is_file())

    async def test_pause_resume_and_sender_filter(self) -> None:
        execute(self.sim, RobotClient(self.folder, "left", "run", "not_connected"), "stay")
        key = execute(self.sim, self.client, "move_ee", pose=[0.05, 0, 0.8, *_UNIT])
        pipe = Pipe(self.folder, paused=True)
        node = BeforeAfterNode(BeforeAfterNode.Params(body="left"))
        task = asyncio.create_task(node.run(pipe.ctx))
        await asyncio.sleep(0.02)
        self.assertFalse(pipe.sent)
        pipe.ctx.receive({"kind": Kind.CONTROL, "op": "resume"})
        await pipe.wait(1)
        await asyncio.sleep(0.15)
        pipe.finish()
        result = await asyncio.wait_for(task, 3)
        self.assertEqual(result.name, "done")
        self.assertEqual(len(pipe.sent), 1)
        self.assertEqual(pipe.sent[0]["to"], "pick")
        self.assertEqual(pipe.sent[0]["data"]["action_id"], key)
        metrics = json.loads((pipe.folder(0) / "metrics.json").read_text(encoding="utf-8"))
        self.assertEqual(metrics["motion"]["distance_cm"], 5)
        self.assertEqual(metrics["surface"]["state"], "unknown")

    async def test_stop_while_paused(self) -> None:
        pipe = Pipe(self.folder, paused=True)
        node = BeforeAfterNode(BeforeAfterNode.Params(body="left"))
        task = asyncio.create_task(node.run(pipe.ctx))
        await asyncio.sleep(0)
        pipe.ctx.receive({"kind": Kind.CONTROL, "op": "stop"})
        self.assertIsNone(await asyncio.wait_for(task, 2))
        self.assertFalse(pipe.sent)
