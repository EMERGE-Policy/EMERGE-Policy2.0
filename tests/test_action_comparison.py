"""Exercise action comparison with a scripted RGB-D driver and real graph processes."""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
import shutil
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from emerge.application import load_registry
from emerge.config import init_workspace, load_config
from emerge.graph.builder import GraphBuilder
from emerge.graph.node import Node, NodeContext, Outcome
from emerge.graph.registry import NodeLocator
from emerge.nodes.action_comparison.evidence import _angle, _depth_change, compare
from emerge.runtime import RuntimeService
from emerge.storage import open_storage
from robot import ActionSpec, RobotClient, RobotDriver, run_simulation
from robot.base.protocol.manifest import Body, Manifest
from robot.base.protocol.paths import history_path
from robot.base.protocol.snapshots import EndReason


class _ScriptedDriver(RobotDriver):
    def __init__(self, stopped: Callable[[], bool]) -> None:
        self.stopped = stopped
        self.steps = 0
        self.reading = 1.0
        self.x = 0.0
        self.object_x = 90

    def arms(self) -> dict[str, str]:
        return {"left_arm": "Test arm"}

    def cameras(self) -> dict[str, str]:
        return {"cam_head": "Fixed RGB-D test camera"}

    def actions(self) -> dict[str, ActionSpec]:
        return {"move_ee": ActionSpec("Move", poses=("pose",)), "set_gripper": ActionSpec("Set gripper")}

    def manifest(self) -> Manifest:
        return Manifest({"left": Body("left", ("left_arm",), ("cam_head",))})

    def tick_seconds(self) -> float:
        return 0.01

    def get_joint_positions(self, arm: str) -> list[float]:
        return [0.0] * 6

    def get_ee_pose(self, arm: str) -> list[float]:
        return [self.x, 0, 1, 1, 0, 0, 0]

    def get_gripper(self, arm: str) -> float:
        return self.reading

    def get_images(self) -> dict[str, np.ndarray]:
        image = np.full((240, 320, 3), (34, 56, 70), dtype=np.uint8)
        image[100:140, self.object_x:self.object_x + 36] = (245, 188, 66)
        return {"cam_head": image}

    def get_depths(self) -> dict[str, np.ndarray]:
        depth = np.full((240, 320), 1.2, dtype=np.float32)
        depth[100:140, self.object_x:self.object_x + 36] = 0.8
        return {"cam_head": depth}

    def get_intrinsics(self, camera: str) -> np.ndarray:
        return np.array([[200, 0, 160], [0, 200, 120], [0, 0, 1]])

    def get_extrinsics(self, camera: str) -> np.ndarray:
        return np.eye(4)

    def get_score(self) -> float:
        return 0

    def is_success(self) -> bool:
        return False

    def get_steps(self) -> int:
        return self.steps

    def get_step_limit(self) -> int | None:
        return None

    def get_end_reason(self) -> EndReason | None:
        return None

    def execute_action(self, actions: dict[str, dict[str, Any]]) -> dict[str, str]:
        self.steps += 1
        action = actions["left_arm"]
        if action["action_type"] == "move_ee":
            if self.steps == 1:
                return {}
            self.x = action["parameters"]["pose"][0] - 0.01
            self.object_x += 50
        else:
            self.reading = 0.42 if self.steps == 4 else 0.19
        return {"left_arm": "Scripted action completed."}

    def save_scene(self, path: Path) -> None:
        raise AssertionError("scene saving is disabled for this test")

    def load_scene(self, path: Path) -> None:
        raise AssertionError("the test starts in a new session")

    def start(self) -> None:
        pass

    def close(self) -> None:
        pass

    def is_finished(self) -> bool:
        return self.stopped()


def _run_driver(session: Path, stopped: Callable[[], bool]) -> None:
    run_simulation(_ScriptedDriver(stopped), session, save_scene=False)


class _ProbeNode(Node):
    """Collect through the same graph connection an operating node uses."""

    name = "comparison_probe"
    outcomes = ("done",)

    async def run(self, ctx: NodeContext) -> Outcome:
        received = []
        async for message in ctx.iter_messages():
            received.append({"text": message.text, "data": dict(message.data or {})})
            if len(received) == 3:
                (ctx.artifacts_dir / "received.json").write_text(json.dumps(received), encoding="utf-8")
                return Outcome("done")
        return Outcome("done")


class ActionComparisonTest(unittest.IsolatedAsyncioTestCase):
    async def test_driver_to_graph_connection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "workspace"
            init_workspace(workspace)
            config = load_config(workspace)
            session = workspace / "sessions" / "comparison"
            registry = load_registry(config, session)
            registry.register(_ProbeNode, locator=NodeLocator(origin="module", module=__name__))
            storage = await open_storage(session)
            await storage.create_session(session.name)
            runtime = await RuntimeService.open(storage, config, registry)
            context = multiprocessing.get_context("spawn")
            stop = context.Event()
            simulation = context.Process(target=_run_driver, args=(session, stop.is_set))
            simulation.start()
            try:
                await self._wait_until(lambda: (session / "robot" / "status.json").is_file())
                graph = (
                    GraphBuilder(registry).add_node("operator", _ProbeNode.name)
                    .add_node("review", "action_comparison", params={
                        "body": "left", "camera": "cam_head", "empty_gripper": 0.19,
                    }).connect_nodes("operator", "review").build()
                )
                run = await runtime.start_run(graph)
                robot = RobotClient(session, "left", run=run.run_id, node="operator")
                outsider = RobotClient(session, "left", run=run.run_id, node="unconnected")
                move_id = await self._action(robot, "move_ee", {"pose": [0.06, 0, 1, 1, 0, 0, 0]})
                await self._action(outsider, "set_gripper", {"gripper": 0})
                contact_id = await self._action(robot, "set_gripper", {"gripper": 0})
                empty_id = await self._action(robot, "set_gripper", {"gripper": 0})
                detail = await runtime.node_detail(run.run_id, "operator")
                received_path = session / detail.artifacts_dir / "received.json"
                await self._wait_until(received_path.is_file)
                received = json.loads(received_path.read_text(encoding="utf-8"))
                move, contact, empty = [entry["data"] for entry in received]
                self.assertEqual([entry["action_id"] for entry in (move, contact, empty)], [
                    move_id, contact_id, empty_id,
                ])
                self.assertEqual([(d["before_tick"], d["after_tick"]) for d in (move, contact, empty)],
                                 [(0, 2), (3, 4), (4, 5)])
                self.assertAlmostEqual(move["distance_cm"], 5.0)
                self.assertAlmostEqual(move["target_error_cm"], 1.0)
                self.assertAlmostEqual(move["apparent_shift_cm"], 20.0, places=4)
                self.assertIsNone(contact["apparent_shift_cm"])
                self.assertEqual(contact["grasp_hint"], "possible_contact")
                self.assertEqual(empty["grasp_hint"], "likely_empty")
                review = await runtime.node_detail(run.run_id, "review")
                comparison = session / review.artifacts_dir / "comparisons" / move_id / "comparison.png"
                with Image.open(comparison) as image:
                    image.verify()
                if output := os.environ.get("EMERGE_COMPARISON_ARTIFACTS"):
                    folder = Path(output)
                    folder.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(comparison, folder / "comparison.png")
                    shutil.copyfile(received_path, folder / "received.json")
                offset, completions = robot.read_action_completions()
                history = history_path(robot.folder)
                self.assertEqual(len(completions), 4)
                self.assertEqual(offset, history.stat().st_size)
                missing = compare(robot, completions[0], "missing_camera", None, 0.03)
                self.assertIsNone(missing[1])
                self.assertIn("camera observations missing", missing[0])
                # Legacy records and a partial final write must not fabricate execution pairs.
                with history.open("ab") as stream:
                    stream.write(b'{"id":"legacy"}\n{"id":"partial"')
                next_offset, new = robot.read_action_completions(offset)
                self.assertEqual(next_offset, offset + len(b'{"id":"legacy"}\n'))
                self.assertEqual(new, [])
                with history.open("ab") as stream:
                    stream.write(b"}\n")
                self.assertEqual(robot.read_action_completions(next_offset), (history.stat().st_size, []))
            finally:
                try:
                    await runtime.aclose()
                finally:
                    stop.set()
                    await asyncio.to_thread(simulation.join, 5)
                    if simulation.is_alive():
                        simulation.terminate()
                        await asyncio.to_thread(simulation.join)
                    await storage.aclose()
                    self.assertEqual(simulation.exitcode, 0)
                    simulation.close()

    async def _action(self, robot: RobotClient, action: str, parameters: dict[str, Any]) -> str:
        arm = "left_arm"
        action_id = robot.send_action({arm: {"action_type": action, "parameters": parameters}})[arm]
        for _ in range(500):
            current = robot.read_action(arm)
            if current and current["id"] == action_id and current["status"] == "completed":
                return action_id
            await asyncio.sleep(0.01)
        self.fail(f"test action {action_id} did not finish")

    async def _wait_until(self, ready: Callable[[], bool]) -> None:
        async with asyncio.timeout(15):
            while not ready():
                await asyncio.sleep(0.02)


class EvidenceTest(unittest.TestCase):
    def test_quaternion_sign(self) -> None:
        start = np.array([1, 0, 0, 0])
        self.assertEqual(_angle(start, -start), 0)
        self.assertAlmostEqual(_angle(start, np.array([1, 0, 0, 1])), 90)

    def test_no_common_depth_and_one_sided_change(self) -> None:
        before = np.ones((20, 20))
        calibration = np.eye(3).tolist()
        text, _, shift = _depth_change(before, np.full_like(before, np.nan), calibration, (20, 20))
        self.assertIn("no shared valid depth", text)
        self.assertIsNone(shift)
        text, regions, shift = _depth_change(before, before + 0.1, calibration, (20, 20))
        self.assertIn("indeterminate", text)
        self.assertIsNotNone(regions[0])
        self.assertIsNone(regions[1])
        self.assertIsNone(shift)
