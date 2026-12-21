from __future__ import annotations

import asyncio
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np

from emerge.graph.messages import Peer
from emerge.nodes.action_comparison.node import ActionComparisonNode, _ready_groups
from emerge.storage.artifacts import ref_dir
from robot import RobotClient
from robot.base.protocol.actions import ActionFile
from robot.base.protocol.fileio import write_json
from robot.base.protocol.manifest import Manifest
from robot.base.simulation.driver import ActionSpec, RobotDriver
from robot.base.simulation.loop import run_simulation


def _body(session: Path, body: str = "left") -> Path:
    folder = session / "robot" / body
    folder.mkdir(parents=True, exist_ok=True)
    write_json(
        folder / "body.json",
        {
            "base_pose": None,
            "arms": {"left_arm": "test arm"},
            "cameras": {},
            "actions": {"move_ee": "pose: end-effector target"},
            "grippers": {"left_arm": []},
        },
    )
    return folder


def _write_snapshot(session: Path, tick: int, pose: list[float], gripper: float = 1.0) -> None:
    folder = session / "robot" / "left" / "obs" / str(tick)
    folder.mkdir(parents=True, exist_ok=True)
    write_json(
        folder / "state.json",
        {
            "tick": tick,
            "arms": {
                "left_arm": {"joint_positions": [0.0] * 6, "ee_pose": pose, "gripper": gripper}
            },
        },
    )
    write_json(folder / "observation.json", {"tick": tick, "cameras": {}, "extra": {}})


def _write_two_arm_snapshot(session: Path, tick: int) -> None:
    folder = session / "robot" / "left" / "obs" / str(tick)
    folder.mkdir(parents=True, exist_ok=True)
    shifted = tick != 0
    arms = {}
    for arm, delta in (("left_arm", 0.03), ("right_arm", 0.04)):
        ee_pose = [delta if shifted else 0.0, 0.0, 0.8, 1.0, 0.0, 0.0, 0.0]
        arms[arm] = {"joint_positions": [0.0] * 6, "ee_pose": ee_pose, "gripper": 1.0}
    write_json(folder / "state.json", {"tick": tick, "arms": arms})
    write_json(folder / "observation.json", {"tick": tick, "cameras": {}, "extra": {}})


def _wait_until(predicate: Any, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("timed out waiting for the test condition")


class HistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        _body(self.root)

    def test_send_action_records_the_node_and_read_history_waits_for_a_whole_line(self) -> None:
        write_json(
            self.root / "robot" / "left" / "action.json",
            {"left_arm": {"holder": None, "action": None}},
        )
        robot = RobotClient(self.root, "left", run="run-1", node="robot_left")
        pose = [0.01, 0.02, 0.8, 1.0, 0.0, 0.0, 0.0]
        robot.send_action({"left_arm": {"action_type": "move_ee", "parameters": {"pose": pose}}})
        action = ActionFile.read(robot.folder).arm("left_arm").action
        assert action is not None
        self.assertEqual(action.node, "robot_left")
        self.assertEqual(action.to_json()["node"], "robot_left")
        history = robot.folder / "history.jsonl"
        first = {"id": "first", "run": "run-1", "node": "robot_left", "arm": "left_arm", "before_tick": 0,
                 "after_tick": 2}
        second = {"id": "second", "run": "run-1", "node": "robot_left", "arm": "left_arm", "before_tick": 2,
                  "after_tick": 5}
        first_bytes = (json.dumps(first) + "\n").encode()
        second_bytes = (json.dumps(second) + "\n").encode()
        history.write_bytes(first_bytes + second_bytes[:-1])
        records, offset = robot.read_history()
        self.assertEqual(records, [first])
        self.assertEqual(offset, len(first_bytes))
        self.assertEqual(robot.read_history(offset), ([], offset))
        with history.open("ab") as stream:
            stream.write(second_bytes[-1:])
        records, offset = robot.read_history(offset)
        self.assertEqual(records, [second])
        self.assertEqual(offset, len(first_bytes) + len(second_bytes))
        self.assertEqual(robot.read_history(offset), ([], offset))
        self.assertEqual(RobotClient(self.root, "left").read_history(), ([first, second], offset))

    def test_ready_groups_wait_for_every_record_of_an_execution_batch(self) -> None:
        first = {"id": "a1", "run": "run-1", "node": "robot_left", "arm": "left_arm", "before_tick": 2,
                 "after_tick": 5, "execution_id": "execution-1", "execution_size": 2}
        second = {**first, "id": "a2", "arm": "right_arm"}
        ready, waiting = _ready_groups([first], "run-1", {"robot_left"})
        self.assertEqual(ready, [])
        self.assertEqual(waiting, [first])
        ready, waiting = _ready_groups(waiting + [second], "run-1", {"robot_left"})
        self.assertEqual(waiting, [])
        self.assertEqual(len(ready), 1)
        self.assertEqual([record["arm"] for record in ready[0]], ["left_arm", "right_arm"])
        self.assertEqual(_ready_groups([first], "another-run", {"robot_left"}), ([], []))


class _FakeDriver(RobotDriver):
    """A one-arm, one-camera driver that executes each action in one tick and stops on request."""

    def __init__(self, ticks_needed: int = 1) -> None:
        self.pose = [0.0, 0.0, 0.8, 1.0, 0.0, 0.0, 0.0]
        self.opening = 1.0
        self.finished = False
        self.failures: list[BaseException] = []
        self.ticks_needed = ticks_needed
        self._ticks: dict[str, int] = {}

    def arms(self) -> dict[str, str]:
        return {"left_arm": "test arm"}

    def cameras(self) -> dict[str, str]:
        return {"cam": "fixed test camera"}

    def actions(self) -> dict[str, ActionSpec]:
        return {"move_ee": ActionSpec("pose: end-effector target", poses=("pose",))}

    def manifest(self) -> Manifest:
        return Manifest.from_json({"bodies": {"left": {"arms": ["left_arm"], "cameras": ["cam"]}}})

    def tick_seconds(self) -> float:
        return 0.01

    def get_joint_positions(self, arm: str) -> list[float]:
        return [0.0] * 6

    def get_ee_pose(self, arm: str) -> list[float]:
        return list(self.pose)

    def get_gripper(self, arm: str) -> float:
        return self.opening

    def get_images(self) -> dict[str, np.ndarray]:
        return {"cam": np.zeros((12, 16, 3), dtype=np.uint8)}

    def get_intrinsics(self, camera: str) -> np.ndarray:
        return np.array([[10.0, 0.0, 8.0], [0.0, 10.0, 6.0], [0.0, 0.0, 1.0]])

    def get_extrinsics(self, camera: str) -> np.ndarray:
        return np.eye(4)

    def get_score(self) -> float:
        return 0.0

    def is_success(self) -> bool:
        return False

    def get_steps(self) -> int:
        return 0

    def get_step_limit(self) -> int | None:
        return None

    def get_end_reason(self) -> None:
        return None

    def execute_action(self, actions: dict[str, dict[str, Any]]) -> dict[str, str]:
        results = {}
        for arm, action in actions.items():
            parameters = action["parameters"]
            if "pose" in parameters:
                self.pose = list(parameters["pose"])
            if "gripper" in parameters:
                self.opening = float(parameters["gripper"])
            self._ticks[action["id"]] = self._ticks.get(action["id"], 0) + 1
            if self._ticks[action["id"]] >= self.ticks_needed:
                results[arm] = f"Ran {action['action_type']} on {arm}."
        return results

    def save_scene(self, path: Path) -> None:
        path.write_text("{}")

    def load_scene(self, path: Path) -> None:
        pass

    def start(self) -> None:
        pass

    def close(self) -> None:
        pass

    def is_finished(self) -> bool:
        return self.finished


class _InterruptDriver(_FakeDriver):
    """Starts an action, moves the world one tick, and blocks before returning that still-unfinished tick."""

    def __init__(self) -> None:
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()
        self.first = True

    def execute_action(self, actions: dict[str, dict[str, Any]]) -> dict[str, str]:
        if self.first:
            self.first = False
            self.pose[0] += 0.01
            self.opening = 0.9
            self.started.set()
            if not self.release.wait(5):
                raise RuntimeError("test did not release the blocked driver")
            return {}
        return super().execute_action(actions)


class _TwoBodyDriver(_FakeDriver):
    """Two bodies, each with one arm, moving in the same execution."""

    def __init__(self) -> None:
        super().__init__()
        self.poses = {arm: [0.0, 0.0, 0.8, 1.0, 0.0, 0.0, 0.0] for arm in ("left_arm", "right_arm")}
        self.openings = {"left_arm": 1.0, "right_arm": 1.0}

    def arms(self) -> dict[str, str]:
        return {"left_arm": "test arm", "right_arm": "test arm"}

    def cameras(self) -> dict[str, str]:
        return {}

    def manifest(self) -> Manifest:
        return Manifest.from_json(
            {"bodies": {"left": {"arms": ["left_arm"]}, "right": {"arms": ["right_arm"]}}}
        )

    def get_joint_positions(self, arm: str) -> list[float]:
        return [0.0] * 6

    def get_ee_pose(self, arm: str) -> list[float]:
        return list(self.poses[arm])

    def get_gripper(self, arm: str) -> float:
        return self.openings[arm]

    def get_images(self) -> dict[str, np.ndarray]:
        return {}

    def execute_action(self, actions: dict[str, dict[str, Any]]) -> dict[str, str]:
        results = {}
        for arm, action in actions.items():
            parameters = action["parameters"]
            if "pose" in parameters:
                self.poses[arm] = list(parameters["pose"])
            if "gripper" in parameters:
                self.openings[arm] = float(parameters["gripper"])
            results[arm] = f"Ran {action['action_type']} on {arm}."
        return results


class SimulationHistoryTests(unittest.TestCase):
    def test_real_simulation_writes_origin_and_snapshot_pair_into_history(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            session = Path(directory)
            driver = _FakeDriver(ticks_needed=3)
            errors: list[BaseException] = []

            def run() -> None:
                try:
                    run_simulation(
                        driver,
                        session,
                        poll_interval=0.005,
                        jpeg_quality=70,
                        save_scene=False,
                        record=False,
                    )
                except Exception as error:  # noqa: BLE001 - surfaced by the test below
                    errors.append(error)

            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            self.addCleanup(thread.join, 3)
            robot_folder = session / "robot" / "left"
            _wait_until(lambda: (robot_folder / "state.json").is_file())
            robot = RobotClient(session, "left", run="run-1", node="robot_left")
            target = [0.04, 0.01, 0.8, 1.0, 0.0, 0.0, 0.0]
            robot.send_action(
                {"left_arm": {"action_type": "move_ee", "parameters": {"pose": target, "gripper": 0.19}}}
            )
            _wait_until(lambda: (robot_folder / "history.jsonl").is_file())
            records, _ = robot.read_history()
            self.assertEqual(len(records), 1)
            record = records[0]
            self.assertEqual(record["id"], robot.read_action("left_arm")["id"])
            self.assertEqual(record["node"], "robot_left")
            self.assertEqual(record["run"], "run-1")
            self.assertEqual(record["arm"], "left_arm")
            # The action ran three simulation steps between snapshots; the pair spans the whole execution.
            self.assertEqual((record["before_tick"], record["after_tick"]), (0, 3))
            self.assertEqual(record["status"], "completed")
            self.assertIn("Ran move_ee", record["result"])
            self.assertEqual(record["execution_size"], 1)
            self.assertIsInstance(record["execution_id"], str)
            after = robot.read_state()
            assert after is not None
            self.assertEqual(after["tick"], 3)
            self.assertEqual(after["arms"]["left_arm"]["ee_pose"], target)
            self.assertAlmostEqual(after["arms"]["left_arm"]["gripper"], 0.19)
            current = robot.read_action("left_arm")
            assert current is not None
            self.assertEqual(
                (current["node"], current["before_tick"], current["after_tick"]),
                ("robot_left", 0, 3),
            )
            driver.finished = True
            thread.join(3)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])

    def test_two_bodies_in_one_execution_each_count_only_their_own_history_records(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            session = Path(directory)
            driver = _TwoBodyDriver()
            errors: list[BaseException] = []

            def run() -> None:
                try:
                    run_simulation(
                        driver,
                        session,
                        poll_interval=0.005,
                        jpeg_quality=70,
                        save_scene=False,
                        record=False,
                    )
                except Exception as error:  # noqa: BLE001 - surfaced by the test
                    errors.append(error)

            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            self.addCleanup(thread.join, 3)
            robot_folder = session / "robot"
            _wait_until(
                lambda: (robot_folder / "left" / "state.json").is_file()
                and (robot_folder / "right" / "state.json").is_file()
            )
            left = RobotClient(session, "left", run="run-1", node="actor_left")
            right = RobotClient(session, "right", run="run-1", node="actor_right")
            left.hold("left_arm")
            right.hold("right_arm")
            left.send_action(
                {"left_arm": {"action_type": "move_ee", "parameters": {"pose": [0.01, 0.0, 0.8, 1.0, 0.0, 0.0, 0.0]}}}
            )
            right.send_action(
                {"right_arm": {"action_type": "move_ee", "parameters": {"pose": [0.02, 0.0, 0.8, 1.0, 0.0, 0.0, 0.0]}}}
            )
            left_history = robot_folder / "left" / "history.jsonl"
            right_history = robot_folder / "right" / "history.jsonl"
            _wait_until(
                lambda: all(path.is_file() and path.read_bytes().endswith(b"\n")
                            for path in (left_history, right_history))
            )
            left_records, _ = left.read_history()
            right_records, _ = right.read_history()
            self.assertEqual(len(left_records), 1)
            self.assertEqual(len(right_records), 1)
            self.assertEqual(left_records[0]["execution_size"], 1)
            self.assertEqual(right_records[0]["execution_size"], 1)
            self.assertEqual(left_records[0]["execution_id"], right_records[0]["execution_id"])
            ready_left, waiting_left = _ready_groups(left_records, "run-1", {"actor_left"})
            ready_right, waiting_right = _ready_groups(right_records, "run-1", {"actor_right"})
            self.assertEqual((len(ready_left), waiting_left), (1, []))
            self.assertEqual((len(ready_right), waiting_right), (1, []))
            driver.finished = True
            thread.join(3)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])

    def test_interrupted_execution_publishes_the_before_tick_of_the_next_run(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            session = Path(directory)
            driver = _InterruptDriver()
            errors: list[BaseException] = []

            def run() -> None:
                try:
                    run_simulation(
                        driver,
                        session,
                        poll_interval=0.005,
                        jpeg_quality=70,
                        save_scene=False,
                        record=False,
                    )
                except Exception as error:  # noqa: BLE001 - surfaced by the test
                    errors.append(error)

            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            self.addCleanup(thread.join, 3)
            robot_folder = session / "robot" / "left"
            _wait_until(lambda: (robot_folder / "state.json").is_file())
            first = RobotClient(session, "left", run="run-1", node="actor_1")
            second = RobotClient(session, "left", run="run-2", node="actor_2")
            first.send_action(
                {"left_arm": {"action_type": "move_ee", "parameters": {"pose": [0.02, 0.0, 0.8, 1.0, 0.0, 0.0, 0.0]}}}
            )
            self.assertTrue(driver.started.wait(3))
            # The old run is still blocked inside its first tick; the new run takes its action over.
            second.send_action(
                {"left_arm": {"action_type": "move_ee", "parameters": {"pose": [0.03, 0.0, 0.8, 1.0, 0.0, 0.0, 0.0]}}}
            )
            driver.release.set()
            _wait_until(
                lambda: any(
                    record.get("run") == "run-2" and record.get("status") == "completed"
                    for record in second.read_history()[0]
                )
            )
            records, _ = second.read_history()
            old = next(record for record in records if record.get("run") == "run-1")
            new = next(record for record in records if record.get("run") == "run-2")
            self.assertEqual(old["status"], "failed")
            self.assertIn("replaced", old["result"])
            self.assertNotIn("before_tick", old)
            self.assertEqual((new["before_tick"], new["after_tick"]), (1, 2))
            # The interrupted execution's state after its first tick is the next run's before snapshot.
            assert second.read_state(1) is not None
            assert second.read_observation(1) is not None
            self.assertEqual(second.read_state()["tick"], 2)
            driver.finished = True
            thread.join(3)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])


class _FakeContext:
    def __init__(self, session: Path, peers: list[Peer]) -> None:
        self.session_dir = session
        self.node_id = "compare_left"
        self.instance_id = "compare_left@v1"
        self.run_id = "run-1"
        self._peers = peers
        self.messages: list[dict[str, Any]] = []

    async def wait_for_run_permission(self) -> bool:
        return True

    async def take_messages(self) -> tuple[Any, ...]:
        return ()

    def peers(self) -> tuple[Peer, ...]:
        return tuple(self._peers)

    def ref_dir(self, ref: Any) -> Path:
        return ref_dir(self.session_dir, self.run_id, ref)

    async def send_message(
        self, to: str, *, text: str | None = None, data: Any = None, refs: Any = ()
    ) -> SimpleNamespace:
        self.messages.append({"to": to, "text": text, "data": data, "refs": tuple(refs)})
        self._peers = [
            peer.model_copy(update={"state": "ended", "outcome": "done"}) if peer.node == to else peer
            for peer in self._peers
        ]
        return SimpleNamespace(sender=self.node_id, text=text)


class NodeRunTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        _body(self.root)
        before_pose = [0.0, 0.0, 0.8, 1.0, 0.0, 0.0, 0.0]
        after_pose = [0.05, 0.0, 0.8, 1.0, 0.0, 0.0, 0.0]
        _write_snapshot(self.root, 0, before_pose, 1.0)
        _write_snapshot(self.root, 4, after_pose, 0.19)
        good = {
            "id": "a-good",
            "run": "run-1",
            "node": "robot_left",
            "arm": "left_arm",
            "action_type": "move_ee",
            "parameters": {"pose": after_pose, "gripper": 0.0},
            "status": "completed",
            "result": "Ran move_ee on left_arm.",
            "before_tick": 0,
            "after_tick": 4,
            "execution_id": "execution-good",
            "execution_size": 1,
        }
        old = {**good, "id": "a-old", "run": "old-run", "before_tick": 0, "after_tick": 1}
        other = {**good, "id": "a-other", "node": "someone_else"}
        no_pair = {**good, "id": "a-no-pair", "before_tick": None, "after_tick": None}
        records = [old, other, no_pair, good]
        (self.root / "robot" / "left" / "history.jsonl").write_text(
            "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8"
        )

    async def test_one_group_is_sent_with_structured_data_and_saved_image(self) -> None:
        context = _FakeContext(
            self.root, [Peer(node="robot_left", type="robot_agent", state="running")]
        )
        node = ActionComparisonNode(ActionComparisonNode.Params(body="left"))
        outcome = await node.run(context)  # type: ignore[arg-type]
        self.assertEqual(outcome.name, "done")
        self.assertIn("compared 1 action completion", outcome.reason)
        self.assertEqual(len(context.messages), 1)
        message = context.messages[0]
        self.assertEqual(message["to"], "robot_left")
        self.assertIn("[Action comparison] body 'left', tick 0 -> 4", message["text"])
        self.assertIn("Pose-target error 0.00 cm and 0.00 deg: reached", message["text"])
        self.assertIn("closed on nothing (empty)", message["text"])
        data = message["data"]
        self.assertEqual(data["requester"], "robot_left")
        self.assertEqual((data["before_tick"], data["after_tick"]), (0, 4))
        self.assertEqual(data["arms"][0]["arm"], "left_arm")
        self.assertEqual(data["arms"][0]["grasp_hint"], "empty")
        self.assertEqual(data["scene"]["kind"], "unavailable")
        self.assertEqual(len(message["refs"]), 1)
        reference = message["refs"][0]
        self.assertEqual(reference.folder, "comparisons")
        self.assertEqual(reference.key, "a-good")
        image_path = context.ref_dir(reference) / "comparison.png"
        self.assertTrue(image_path.is_file())
        self.assertGreater(image_path.stat().st_size, 1000)

    async def test_no_connected_node_ends_without_reading_actions(self) -> None:
        context = _FakeContext(self.root, [])
        node = ActionComparisonNode(ActionComparisonNode.Params(body="left"))
        outcome = await node.run(context)  # type: ignore[arg-type]
        self.assertEqual(outcome.name, "done")
        self.assertEqual(context.messages, [])

    async def test_delayed_lines_of_one_two_arm_execution_make_one_result(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            session = Path(directory)
            folder = session / "robot" / "left"
            folder.mkdir(parents=True)
            write_json(
                folder / "body.json",
                {
                    "base_pose": None,
                    "arms": {"left_arm": "test arm", "right_arm": "test arm"},
                    "cameras": {},
                    "actions": {"move_ee": "pose: end-effector target"},
                    "grippers": {"left_arm": [], "right_arm": []},
                },
            )
            _write_two_arm_snapshot(session, 0)
            _write_two_arm_snapshot(session, 4)
            first = {
                "id": "a-left",
                "run": "run-1",
                "node": "robot_left",
                "arm": "left_arm",
                "action_type": "stay",
                "parameters": {},
                "status": "completed",
                "result": "Ran stay.",
                "before_tick": 0,
                "after_tick": 4,
                "execution_id": "execution-two-arms",
                "execution_size": 2,
            }
            second = {**first, "id": "a-right", "arm": "right_arm"}
            history = folder / "history.jsonl"
            history.write_text(json.dumps(first) + "\n", encoding="utf-8")
            context = _FakeContext(
                session, [Peer(node="robot_left", type="robot_agent", state="running")]
            )
            node = ActionComparisonNode(ActionComparisonNode.Params(body="left"))
            task = asyncio.create_task(node.run(context))  # type: ignore[arg-type]
            await asyncio.sleep(0.02)
            # The first record names the same execution but the second arm's line has not arrived yet.
            self.assertEqual(context.messages, [])
            with history.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(second) + "\n")
            outcome = await asyncio.wait_for(task, timeout=2)
            self.assertEqual(outcome.name, "done")
            self.assertEqual(len(context.messages), 1)
            data = context.messages[0]["data"]
            self.assertEqual([arm["arm"] for arm in data["arms"]], ["left_arm", "right_arm"])
            self.assertEqual(context.messages[0]["refs"][0].key, "a-left")


if __name__ == "__main__":
    unittest.main()
