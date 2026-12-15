"""Delivery and interruption checks at the boundary between the two agents. No simulator needed."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
from PIL import Image

from emerge.agent.state import TurnContext
from emerge.agent.tool import ToolResult
from emerge.exceptions import StopRequested, ToolError
from emerge.graph.messages import NodeMessage, Ref
from emerge.nodes.coding.node import Author, _targets, deliver_program, dry_run
from emerge.nodes.coding.program import Decision, Expectation, Program, Reading, Review, Trial
from emerge.nodes.robot_agent.tools.programs import Operator, run_program
from tests.test_program import POSE, REQUEST, V1, V2, compile_program


def state(tick: int) -> dict:
    return {"tick": tick, "arms": {"left_arm": {"gripper": .42, "ee_pose": POSE}}}


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.node = SimpleNamespace(
            session_dir=self.root, run_id="run", node_id="operator", instance_id="operator@v0",
            peers=lambda: [SimpleNamespace(node="author", type="coding")],
            ref_dir=lambda ref: self.root / ref.folder / ref.key,
            wait_for_run_permission=AsyncMock(return_value=True),
        )
        self.program = Program(request=REQUEST, version=1, recipient="operator", run="run", request_seq=1,
                               before=Reading.from_state(state(0), "left_arm"), source=V1)
        self.deps = Operator(self.node, body="left")
        self.ctx = TurnContext.create(self.root, deps=self.deps, run_id="run")
        self.args = {"author": "author", "name": "pickup", "version": 1, "digest": self.program.digest[:12]}

    def message(self, program: Program) -> NodeMessage:
        ref = Ref(producer="author", producer_instance="author@v0", folder="programs", key=program.key)
        folder = self.node.ref_dir(ref)
        folder.mkdir(exist_ok=True, parents=True)
        (folder / "program.json").write_text(program.model_dump_json(), encoding="utf-8")
        return NodeMessage(sender="author", seq=1, timestamp=0, content_time=1, refs=[ref])

    def test_recipient_run_body_and_attached_digest(self) -> None:
        for changes in [{"recipient": "other"}, {"run": "other"}, {"version": 2},
                        {"request": REQUEST.model_copy(update={"body": "right"})}]:
            with self.subTest(change=changes), self.assertRaises(ToolError):
                self.deps.receive(self.message(self.program.model_copy(update=changes)))
        message = self.message(self.program)
        self.deps.receive(message)
        changed = self.program.model_copy(update={"source": V2})
        (self.node.ref_dir(message.refs[0]) / "program.json").write_text(changed.model_dump_json(), encoding="utf-8")
        with self.assertRaises(ToolError):
            self.deps.lookup("author", "pickup", 1)

    def test_forwarded_and_disconnected_deliveries(self) -> None:
        message = self.message(self.program)
        self.deps.receive(message.model_copy(update={"sender": "relay"}))
        self.assertFalse(self.deps.received)
        self.deps.receive(message)
        self.node.peers = lambda: []
        with self.assertRaises(ToolError):
            self.deps.lookup("author", "pickup", 1)

    async def test_uncertain_review_requires_explicit_choice(self) -> None:
        review = Review(version=1, check=Expectation(after=1, expected="continue"), expectation="inconclusive",
                        decision=Decision(matched=0, decision="changed_action", reason="new pose"))
        program = self.program.model_copy(update={"version": 2, "request": REQUEST.model_copy(update={"previous": 1}),
                                                  "reviews": (review,)})
        self.deps.receive(self.message(program))
        response = await run_program.invoke({**self.args, "version": 2, "digest": program.digest[:12]}, self.ctx)
        self.assertTrue(response.is_error)
        self.assertIn("inconclusive review", response.content)
        self.assertFalse((self.root / "trials").exists())

    def camera(self) -> dict:
        path = self.root / "view.png"
        Image.new("RGB", (40, 30)).save(path)
        return {"image": str(path), "depth": None, "extrinsics": np.eye(4),
                "intrinsics": [[15, 0, 20], [0, 15, 15], [0, 0, 1]]}

    def test_depth_at_a_target_is_distinct_from_the_target(self) -> None:
        camera = self.camera()
        steps = compile_program(V1)
        point, = _targets(steps, camera)
        self.assertIsNone(point["observed_depth_m"])
        path = self.root / "view.npz"
        depth = np.full((30, 40), np.nan)
        depth[15, 30] = .27
        np.savez(path, depth=depth)
        camera["depth"] = str(path)
        point, = _targets(steps, camera)
        self.assertEqual(point, {"step": 2, "pixel": [30, 15], "target_depth_m": .3, "observed_depth_m": .27})
        camera["extrinsics"][0, 3] = .1
        self.assertIsNone(_targets(steps, camera)[0]["observed_depth_m"])
        camera["extrinsics"][2, 3] = .4
        self.assertIsNone(_targets(steps, camera)[0]["pixel"])

    async def test_failed_check_invalidates_previous_delivery(self) -> None:
        author = Author(self.node)
        author.request = REQUEST
        author.message = self.message(self.program)
        turn = TurnContext.create(self.root, deps=author, run_id="run")
        with patch("emerge.nodes.coding.node.RobotClient") as client:
            client.return_value.read_state.return_value = state(0)
            client.return_value.read_observation.return_value = {"tick": 0, "cameras": {"cam_head": self.camera()}}
            client.return_value.read_body.return_value = {"actions": ["move_ee", "set_gripper"]}
            self.assertFalse((await dry_run.invoke({"source": V2}, turn)).is_error)
            self.assertFalse((await deliver_program.invoke({"summary": "first"}, turn)).is_error)
            self.assertTrue((await dry_run.invoke({"source": "stay(0)"}, turn)).is_error)
            self.assertIsNone(author.draft)
            self.assertEqual(author.delivery, "")
            self.assertTrue((await deliver_program.invoke({"summary": "again"}, turn)).is_error)

    async def test_changed_snapshot_and_extra_idle_arm_send_nothing(self) -> None:
        self.deps.receive(self.message(self.program))
        module = "emerge.nodes.robot_agent.tools.programs"
        with patch(module + ".RobotClient") as client, patch(module + ".body_names", return_value=["left"]), \
                patch(module + ".library.send_action.invoke", new_callable=AsyncMock) as send:
            robot = client.return_value
            robot.read_body.return_value = {"actions": ["move_ee", "set_gripper"]}
            for held, tick, error in [([], 0, "hold only"), (["left_arm", "other"], 0, "hold only"),
                                      (["left_arm"], 1, "snapshot changed")]:
                robot.held_without_action.return_value = held
                robot.read_state.return_value = state(tick)
                response = await run_program.invoke(self.args, self.ctx)
                self.assertTrue(response.is_error)
                self.assertIn(error, response.content)
            send.assert_not_awaited()
            self.assertFalse((self.root / "trials").exists())

    async def test_interruption_keeps_prior_result_and_stops_before_lift(self) -> None:
        self.deps.receive(self.message(self.program))
        self.node.wait_for_run_permission.side_effect = [True, False]
        module = "emerge.nodes.robot_agent.tools.programs"
        robot = MagicMock()
        robot.read_body.return_value = {"actions": ["move_ee", "set_gripper"]}
        robot.held_without_action.return_value = ["left_arm"]
        robot.read_state.side_effect = [state(0), state(1)]
        robot.read_action.return_value = {"id": "one", "run": "run", "action_type": "set_gripper",
                                          "parameters": {"gripper": 0.}, "status": "completed", "result": "done"}
        with patch(module + ".RobotClient", return_value=robot), patch(module + ".body_names", return_value=["left"]), \
                patch(module + ".library.send_action.invoke", new_callable=AsyncMock, return_value=ToolResult()) as send:
            with self.assertRaisesRegex(StopRequested, "stop requested"):
                await run_program.invoke(self.args, self.ctx)
            send.assert_awaited_once()
        path = self.node.ref_dir(self.deps.trial_ref(self.program)) / "trial.json"
        self.assertEqual([s.action_id for s in Trial.model_validate_json(path.read_bytes()).samples], ["one"])
