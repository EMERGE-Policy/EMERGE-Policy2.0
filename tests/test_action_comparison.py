"""Run the robot clock with a scripted X5 and synthetic RGB-D observations."""

from __future__ import annotations

import asyncio
import json
import unittest
from contextlib import aclosing
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

import numpy as np
from PIL import Image, ImageDraw
from pydantic import ValidationError

from robot import ActionSpec, RobotClient, RobotDriver, RobotError
from robot.base.protocol.actions import Action, Status
from robot.base.protocol.manifest import Body, Manifest
from robot.base.simulation.loop import _Simulation
from emerge.application import load_registry
from emerge.config import WorkspaceConfig
from emerge.graph.messages import Peer
from emerge.graph.node import Node, NodeContext, Outcome
from emerge.graph.registry import NodeLocator
from emerge.graph.spec import GraphSpec, graph_from_graph_spec
from emerge.nodes.action_comparison.compare import motion
from emerge.nodes.action_comparison.node import ActionComparisonNode, _automatic, compare
from emerge.runtime.service import RuntimeService
from emerge.storage.base import open_storage


def _scene(x: int) -> tuple[np.ndarray, np.ndarray]:
    """A textured block on a plane. Each pixel at the block is 1 mm in the body frame."""
    image = Image.new("RGB", (480, 300), "#dfebee")
    draw = ImageDraw.Draw(image)
    for i in range(0, 481, 30):
        draw.line((i, 0, i, 300), fill="#c2d6dd")
    for j in range(0, 301, 30):
        draw.line((0, j, 480, j), fill="#c2d6dd")
    draw.rectangle((x - 26, 124, x + 26, 176), "#d8582b", "#823821", width=3)
    for dx, dy in ((-14, -14), (14, -14), (0, 0), (-14, 14), (14, 14)):
        draw.ellipse((x + dx - 5, 145 + dy, x + dx + 5, 155 + dy), "#fff2c3")
    depth = np.full((300, 480), 0.85, dtype=np.float32)
    depth[124:177, x - 26:x + 27] = 0.80
    return np.asarray(image), depth


def _simulation(folder: Path, *, paired: bool = False, follows: bool = True) -> _Simulation:
    """A scripted driver with a real clock and snapshot writer. The caller closes it."""
    driver = Mock(spec=RobotDriver)
    arms = ("arm", "early") if paired else ("arm",)
    driver.manifest.return_value = Manifest({"left": Body("left", arms, ("head",))})
    driver.arms.return_value = dict.fromkeys(arms, "ARX X5 arm")
    driver.cameras.return_value = {"head": "Fixed overhead camera"}
    driver.actions.return_value = {"move_ee": ActionSpec("Move", ("pose",)), "set_gripper": ActionSpec("Close")}
    driver.gripper.return_value = []
    driver.get_joint_positions.return_value = [0.0] * 6
    driver.get_extra.return_value = {}
    driver.get_score.return_value = 0
    driver.is_success.return_value = False
    driver.get_step_limit.return_value = 100
    driver.get_end_reason.return_value = None
    driver.get_intrinsics.return_value = [[800, 0, 240], [0, 800, 150], [0, 0, 1]]
    driver.get_extrinsics.return_value = np.eye(4)
    driver.execute_action.side_effect = [{"early": "Ran."} if paired else {}, {}, {"arm": "Ran."}, {"arm": "Ran."}]
    start, end = _scene(200), _scene(280 if follows else 200)
    driver.get_images.side_effect = [{"head": image} for image, _ in (start, end, end)]
    driver.get_depths.side_effect = [{"head": depth} for _, depth in (start, end, end)]
    driver.get_steps.side_effect = [0, 3, 4]
    driver.get_gripper.side_effect = [g for g in (1.0, 0.68, 0.19) for _ in arms]
    pose = [0.04, 0, 0.8, 1, 0, 0, 0]
    driver.get_ee_pose.side_effect = [p for p in ([-0.04, 0, 0.8, 1, 0, 0, 0], pose, pose) for _ in arms]
    return _Simulation(driver, folder, 0.01, 95, False, False)


def _simulate(folder: Path, run: str = "R1", *, paired: bool = False) -> None:
    """The arm moves 8 cm over three ticks, stopping 1 cm short. A second action closes on air."""
    sim = _simulation(folder, paired=paired)
    try:
        client = RobotClient(folder, "left", run=run, node="pick")
        if not sim.writer.quiet.wait(5):
            raise TimeoutError("first snapshot")
        params = {"pose": [0.05, 0, 0.8, 1, 0, 0, 0], "gripper": 0}
        client.send_action({"arm": {"action_type": "move_ee", "parameters": params}})
        if paired:
            other = RobotClient(folder, "left", run=run, node="helper")
            other.send_action({"early": {"action_type": "set_gripper", "parameters": {"gripper": 0}}})
        for _ in range(3):
            sim._step()
        if not sim.writer.quiet.wait(5):
            raise TimeoutError("move snapshot")
        client.send_action({"arm": {"action_type": "set_gripper", "parameters": {"gripper": 0}}})
        sim._step()
    finally:
        sim.close()


class _Requester(Node):
    """A scripted peer in place of the language model, using the actual graph connection."""

    name = "requester"
    outcomes = ("done",)

    async def run(self, ctx: NodeContext) -> Outcome:
        for arm in ("other", "arm"):
            await ctx.send_message("review", data={
                "body": "left", "arm": arm, "before": "robot/left/obs/0/head.jpg", "after": "robot/left/obs/3/head.jpg",
                "target": [0.05, 0, 0.8, 1, 0, 0, 0], "gripper": 0,
            })
        messages = ctx.iter_messages()
        error = await anext(messages)
        if error.refs or "choose an arm" not in error.text:
            raise AssertionError(error)
        answer = await anext(messages)
        if answer.sender != "review" or answer.refs[0].key != "2":
            raise AssertionError(answer)
        with Image.open(ctx.ref_dir(answer.refs[0]) / "comparison.png") as image:
            image.verify()
        # New actions, without requests. The simulation starts at tick 5 because 0, 3 and 4 already exist.
        _simulate(ctx.session_dir, ctx.run_id)
        move, close = await anext(messages), await anext(messages)
        if "ticks 5 -> 8" not in move.text or "target error 1.00 cm" not in move.text:
            raise AssertionError(move)
        if "ticks 8 -> 9" not in close.text or "likely empty" not in close.text:
            raise AssertionError(close)
        for message in (move, close):
            with Image.open(ctx.ref_dir(message.refs[0]) / "comparison.png") as image:
                image.verify()
        return Outcome("done", move.text)


class ComparisonTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        _simulate(self.folder)
        self.obs = self.folder / "robot/left/obs"
        self.request = ActionComparisonNode.Request(
            body="left", arm="arm", before="robot/left/obs/0/head.jpg", after="robot/left/obs/3/head.jpg",
            target=[0.05, 0, 0.8, 1, 0, 0, 0], gripper=0,
        )

    def test_sender_without_holder_and_published_ticks(self) -> None:
        history = self.obs.parent / "history.jsonl"
        rows = [json.loads(line) for line in history.read_text().splitlines()]
        self.assertEqual([(row["node"], row["before_tick"], row["after_tick"]) for row in rows],
                         [("pick", 0, 3), ("pick", 3, 4)])
        self.assertEqual(RobotClient(self.folder, "left").read_action("arm")["node"], "pick")

    def test_history_and_target_error(self) -> None:
        text, image = compare(self.folder, self.request)
        self.assertIn("ticks 0 -> 3", text)
        self.assertIn("moved 8.00 cm / 0.0 deg", text)
        self.assertIn("target error 1.00 cm", text)
        self.assertIn("possible contact", text)
        self.assertIn("patch moved 80.0 px", text)
        self.assertIn("depth change >1 cm in 9.9%", text)
        self.assertIsNotNone(image)

    def test_arms_share_snapshot_pair(self) -> None:
        with TemporaryDirectory() as folder:
            _simulate(Path(folder).resolve(), paired=True)
            history = Path(folder) / "robot/left/history.jsonl"
            early, move, close = [json.loads(line) for line in history.read_text().splitlines()]
            self.assertEqual((early["node"], move["node"], close["node"]), ("helper", "pick", "pick"))
            self.assertEqual([(r["before_tick"], r["after_tick"]) for r in (early, move, close)],
                             [(0, 3), (0, 3), (3, 4)])

    def test_takeover_mid_motion(self) -> None:
        """A new run replacing a running action cannot claim motion since the previous run's snapshot."""
        with TemporaryDirectory() as name:
            folder = Path(name).resolve()
            sim = _simulation(folder)
            try:
                self.assertTrue(sim.writer.quiet.wait(5))
                command = {"arm": {"action_type": "set_gripper", "parameters": {"gripper": 0}}}
                RobotClient(folder, "left", run="old", node="pick").send_action(command)
                sim._step()
                current = RobotClient(folder, "left", run="new", node="pick")
                current.send_action(command)
                sim._step()
                sim._step()
                self.assertTrue(sim.writer.quiet.wait(5))
                current.send_action(command)
                sim._step()
            finally:
                sim.close()
            history = folder / "robot/left/history.jsonl"
            old, takeover, next_action = [json.loads(line) for line in history.read_text().splitlines()]
            self.assertEqual(old["status"], "failed")
            self.assertEqual(takeover["status"], "completed")
            self.assertNotIn("before_tick", old)
            self.assertNotIn("before_tick", takeover)
            self.assertNotIn("after_tick", takeover)
            self.assertEqual((next_action["before_tick"], next_action["after_tick"]), (3, 4))

    def test_unused_gripper_parameter(self) -> None:
        client = RobotClient(self.folder, "left")
        for kind in ("stay", "go_home", "ego_move_forward"):
            with self.subTest(action_type=kind):
                action = Action(id="other", run="R1", node="pick", action_type=kind,
                                parameters={"gripper": 0}, status=Status.COMPLETED)
                text, _ = _automatic(client, "arm", (3, 4), action)
                self.assertIn("grasp unknown", text)

    def test_x5_empty_threshold(self) -> None:
        path = self.obs / "4/state.json"
        state = json.loads(path.read_text())
        state["arms"]["arm"]["gripper"] = 0.20
        path.write_text(json.dumps(state))
        client = RobotClient(self.folder, "left")
        action = Action(id="close", run="R1", node="pick", action_type="move_joints", status=Status.COMPLETED,
                        parameters={"joints": [0.0] * 6, "gripper": 0})
        self.assertIn("likely empty", _automatic(client, "arm", (3, 4), action)[0])
        body_path = self.obs.parent / "body.json"
        body = json.loads(body_path.read_text())
        body["arms"]["arm"] = "Another gripper"
        body_path.write_text(json.dumps(body))
        self.assertIn("grasp unknown", _automatic(client, "arm", (3, 4), action)[0])

    def test_fixed_camera_preference_and_fallback(self) -> None:
        body_path = self.obs.parent / "body.json"
        body = json.loads(body_path.read_text())
        body["cameras"] = {"wrist": "Wrist camera", "head": "Fixed overhead camera"}
        body_path.write_text(json.dumps(body))
        for tick in (0, 3):
            folder = self.obs / str(tick)
            (folder / "wrist.jpg").write_bytes((folder / "head.jpg").read_bytes())
            path = folder / "observation.json"
            observation = json.loads(path.read_text())
            wrist = deepcopy(observation["cameras"]["head"])
            wrist["image"] = f"robot/left/obs/{tick}/wrist.jpg"
            wrist["extrinsics"][0][3] = tick * 0.01
            observation["cameras"]["wrist"] = wrist
            path.write_text(json.dumps(observation))
        client = RobotClient(self.folder, "left")
        action = Action(id="move", run="R1", node="pick", action_type="move_ee", status=Status.COMPLETED)
        self.assertIn("head ticks", _automatic(client, "arm", (0, 3), action)[0])
        (self.obs / "3/head.jpg").unlink()
        text, image = _automatic(client, "arm", (0, 3), action)
        self.assertIn("wrist ticks", text)
        self.assertIn("camera moved", text)
        self.assertNotIn("patch moved", text)
        self.assertIsNotNone(image)

    def test_invalid_calibration_keeps_state(self) -> None:
        path = self.obs / "3/observation.json"
        observation = json.loads(path.read_text())
        for key, value in (("extrinsics", np.zeros((4, 4))), ("intrinsics", np.zeros((3, 3)))):
            with self.subTest(key=key):
                broken = deepcopy(observation)
                broken["cameras"]["head"][key] = value.tolist()
                path.write_text(json.dumps(broken))
                text, _ = compare(self.folder, self.request)
                self.assertIn("8.00 cm", text)
                self.assertIn("calibration", text)
                self.assertNotIn("patch moved", text)

    def test_ambiguous_matches(self) -> None:
        with Image.open(self.obs / "3/head.jpg") as source:
            image = source.convert("RGB")
        image.paste(image.crop((245, 115, 315, 185)), (155, 115))
        image.save(self.obs / "3/head.jpg", quality=95)
        text, _ = compare(self.folder, self.request)
        self.assertIn("object motion unclear", text)
        self.assertNotIn("patch moved", text)

    def test_failed_action_without_camera(self) -> None:
        action = Action(id="bad", run="R1", node="pick", action_type="move_ee", status=Status.FAILED,
                        parameters={"pose": [1], "gripper": 0})
        (self.obs / "3/observation.json").unlink()
        text, image = _automatic(RobotClient(self.folder, "left"), "arm", (0, 3), action)
        self.assertIsNone(image)
        self.assertIn("8.00 cm", text)
        self.assertIn("grasp unknown", text)
        self.assertNotIn("target error", text)

    def test_closed_on_air(self) -> None:
        self.request.before = self.request.after
        self.request.after = "robot/left/obs/4/head.jpg"
        self.request.target = None
        text, _ = compare(self.folder, self.request)
        self.assertIn("likely empty", text)
        self.assertIn("RGB change 0.0%", text)
        self.assertIn("patch moved 0.0 px", text)
        self.assertNotIn("target error", text)

    def test_no_close_claim_for_partial_command(self) -> None:
        self.request.gripper = 0.68
        self.assertIn("grasp unknown", compare(self.folder, self.request)[0])

    def test_quaternion_distance(self) -> None:
        start = [0, 0, 0, 1, 0, 0, 0]
        self.assertEqual(motion(start, [0, 0, 0, -1, 0, 0, 0]), "0.00 cm / 0.0 deg")
        self.assertEqual(motion(start, [0.03, 0.04, 0, 1, 1, 0, 0]), "5.00 cm / 90.0 deg")

    def test_bad_command(self) -> None:
        for invalid in ({"target": [0] * 7}, {"gripper": -1}, {"target": [float("nan")] * 7}, {"gripper": False}):
            with self.assertRaises(ValidationError):
                ActionComparisonNode.Request.model_validate({**self.request.model_dump(), **invalid})

    def test_wrong_body_arm_or_order(self) -> None:
        for invalid in ({"after": self.request.before}, {"before": "robot/left/obs/4/head.jpg"},
                        {"arm": "other"}, {"body": "../left"}, {"after": "robot/right/obs/3/head.jpg"}):
            with self.assertRaises(RobotError):
                compare(self.folder, self.request.model_copy(update=invalid))

    def test_missing_depth(self) -> None:
        path = self.obs / "3/head_depth.npz"
        path.unlink()
        self.assertIn("depth unavailable", compare(self.folder, self.request)[0])
        np.savez(path, depth=np.full((300, 480), np.nan))
        self.assertIn("depth unavailable", compare(self.folder, self.request)[0])

    def test_object_left_behind(self) -> None:
        for name in ("head.jpg", "head_depth.npz"):
            (self.obs / "3" / name).write_bytes((self.obs / "0" / name).read_bytes())
        text, _ = compare(self.folder, self.request)
        self.assertIn("moved 8.00 cm", text)
        self.assertIn("patch moved 0.0 px (ends 80.0 px from grasp point)", text)

    def test_camera_motion(self) -> None:
        path = self.obs / "3/observation.json"
        observation = json.loads(path.read_text())
        observation["cameras"]["head"]["extrinsics"][0][3] = 0.01
        path.write_text(json.dumps(observation))
        text, image = compare(self.folder, self.request)
        self.assertIn("camera moved", text)
        self.assertNotIn("patch moved", text)
        self.assertIsNotNone(image)

    def test_low_texture(self) -> None:
        Image.new("RGB", (480, 300), "white").save(self.obs / "0/head.jpg")
        self.assertIn("object motion unclear", compare(self.folder, self.request)[0])

    def test_missing_image_keeps_state(self) -> None:
        (self.obs / "3/head.jpg").unlink()
        text, image = compare(self.folder, self.request)
        self.assertIsNone(image)
        self.assertIn("8.00 cm", text)
        self.assertIn("Image unavailable", text)

    def test_wrong_camera(self) -> None:
        path = self.obs / "3/observation.json"
        observation = json.loads(path.read_text())
        observation["cameras"]["wrist"] = observation["cameras"].pop("head")
        path.write_text(json.dumps(observation))
        with self.assertRaisesRegex(RobotError, "same camera"):
            compare(self.folder, self.request)

    def test_grasp_out_of_view(self) -> None:
        path = self.obs / "3/state.json"
        state = json.loads(path.read_text())
        state["arms"]["arm"]["ee_pose"][2] = -1
        path.write_text(json.dumps(state))
        self.assertIn("outside view", compare(self.folder, self.request)[0])

    async def test_history_cursor_and_routing(self) -> None:
        """A restart, an old run, a disconnected sender and a partial append must not produce extra sends."""
        path = self.obs.parent / "history.jsonl"
        first = json.loads(path.read_text().splitlines()[0])
        legacy = {k: v for k, v in first.items() if k not in {"node", "before_tick", "after_tick"}}
        self.assertIsNone(Action.from_json(legacy).node)
        node = ActionComparisonNode()
        ctx = Mock(spec=NodeContext)
        ctx.session_dir = self.folder
        ctx.run_id = "R1"
        ctx.instance_id = "review@v1"
        ctx.node_id = "review"
        ctx.ref_dir.side_effect = lambda ref: self.folder / ref.key
        ctx.take_messages.return_value = ()
        ctx.wait_for_run_permission.return_value = True
        ctx.peers.return_value = (Peer(node="pick", type="robot_agent", state="running"),)
        await node.setup(ctx)
        with path.open("a") as stream:
            stream.write(json.dumps(legacy) + "\n")
            stream.write(json.dumps({**first, "run": "other"}) + "\n")
            stream.write(json.dumps({**first, "node": "elsewhere"}) + "\n")
            stream.write(json.dumps({"run": "R1", "node": "pick"}) + "\n")
            stream.write(json.dumps({**first, "id": "new"}))

        def poll(timeout: float) -> bool:
            if ctx.wait_for_message.call_count == 1:
                ctx.send_message.assert_not_awaited()
                with path.open("a") as stream:
                    stream.write("\n")
            elif ctx.wait_for_message.call_count == 3:
                ctx.peers.return_value = ()
            return False

        ctx.wait_for_message.side_effect = poll
        result = await node.run(ctx)
        self.assertEqual(result.name, "done")
        ctx.send_message.assert_awaited_once()
        self.assertEqual(ctx.send_message.await_args.args, ("pick",))
        self.assertIn("move_ee new", ctx.send_message.await_args.kwargs["text"])

    async def test_graph_round_trip(self) -> None:
        config_path = Path(__file__).resolve().parents[1] / "emerge/workspace_template/config.json"
        config = WorkspaceConfig.model_validate_json(config_path.read_text())
        config._workspace = self.folder
        registry = load_registry(config, self.folder)
        registry.register(_Requester, NodeLocator(origin="module", module=__name__))
        spec = GraphSpec.model_validate({
            "format": "emerge.graph-spec/v1",
            "nodes": {
                "pick": {"type": "requester"},
                "review": {"type": "action_comparison", "connected": ["pick"]},
            },
        })
        graph = graph_from_graph_spec(spec, registry)
        async with aclosing(await open_storage(self.folder)) as storage:
            await storage.create_session("comparison")
            async with aclosing(await RuntimeService.open(storage, config, registry)) as runtime:
                run = await runtime.start_run(graph)
                async with asyncio.timeout(30):
                    while (report := await runtime.status(run.run_id)).run.status != "idle":
                        await asyncio.sleep(0.05)
                nodes = {node.node_id: node for node in report.nodes}
                self.assertEqual(nodes["review"].outcome, "done", report)
                self.assertEqual(nodes["pick"].outcome, "done", report)
                self.assertIn("sent 4", nodes["review"].reason)
                self.assertIn("8.00 cm", nodes["pick"].reason)
                await runtime.end_run(run.run_id)
