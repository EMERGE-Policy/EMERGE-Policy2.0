from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from emerge.exceptions import NodeError
from emerge.graph.messages import NodeMessage
from emerge.nodes.grasp_preview.node import GraspPreviewNode, _source_tick
from emerge.nodes.robot_agent.agent import _incoming_text
from emerge.runtime.bus import MessageBus
from emerge.runtime.context import RuntimeNodeContext
from emerge.runtime.transcript import _exchange, entry_heading
from emerge.storage.base import QueuedNodeMessage


def _message(**changes: Any) -> NodeMessage:
    values: dict[str, Any] = {
        "sender": "robot_left",
        "seq": 1,
        "timestamp": 123.0,
        "content_time": 4,
        "text": "object moved",
        "data": {"why": "moved"},
    }
    values.update(changes)
    return NodeMessage(**values)


class MessageTickTests(unittest.IsolatedAsyncioTestCase):
    def test_tick_is_optional_non_negative_and_survives_serialization(self) -> None:
        message = _message(tick=17)
        self.assertEqual(message.tick, 17)
        dumped = message.model_dump(mode="json")
        self.assertEqual(dumped["tick"], 17)
        self.assertEqual(dumped["content_time"], 4)
        self.assertEqual(NodeMessage.model_validate(dumped).tick, 17)
        self.assertIsNone(_message().tick)
        with self.assertRaises(ValidationError):
            _message(tick=-1)
        queued = QueuedNodeMessage(
            run_id="run-1", node_id="right", instance_id="right@v1", seq=1, message=message, queued_at=1.0
        )
        restored = QueuedNodeMessage.model_validate(queued.model_dump(mode="json"))
        self.assertEqual(restored.message.tick, 17)

    async def test_node_context_passes_tick_to_the_bus_request_and_rejects_a_bad_one(self) -> None:
        captured: list[dict[str, Any]] = []

        async def request(payload: dict[str, Any]) -> dict[str, Any]:
            captured.append(payload)
            return _message(sender="robot_left", tick=payload["tick"]).model_dump(mode="json")

        context = object.__new__(RuntimeNodeContext)
        context.node_id = "compare_left"
        context.instance_id = "compare_left@v1"
        context._request = request  # type: ignore[method-assign]
        sent = await context.send_message("robot_left", text="object moved", tick=42)
        self.assertEqual(captured[0]["kind"], "send")
        self.assertEqual(captured[0]["tick"], 42)
        self.assertEqual(sent.tick, 42)
        await context.send_message("robot_left", text="no observation")
        self.assertIsNone(captured[1]["tick"])
        for bad in (-1, True, 1.5, "7"):
            with self.assertRaises(NodeError):
                await context.send_message("robot_left", text="bad", tick=bad)  # type: ignore[arg-type]

    async def test_bus_send_handler_forwards_tick_from_the_node_pipe_and_replies_with_it(self) -> None:
        class Process:
            node_id = "robot_left"
            instance_id = "robot_left@v1"
            acts_on_environment = False

            def __init__(self) -> None:
                self.sent: list[dict[str, Any]] = []

            def send(self, message: dict[str, Any]) -> None:
                self.sent.append(message)

        class Lifecycle:
            def __init__(self) -> None:
                self.tick: int | None = None

            async def deliver(self, node_id: str, **values: Any) -> tuple[None, NodeMessage, bool]:
                self.tick = values["tick"]
                return None, _message(tick=self.tick), False

        bus = object.__new__(MessageBus)
        bus.lifecycle = Lifecycle()
        process = Process()
        await MessageBus._send(
            bus,
            process,
            {"req": 4, "to": "preview", "text": "look", "data": None, "refs": [], "tick": 23},
        )
        self.assertEqual(bus.lifecycle.tick, 23)
        self.assertEqual(process.sent[0]["result"]["tick"], 23)

    def test_robot_agent_shows_tick_beside_the_sender_heading(self) -> None:
        text = _incoming_text(_message(tick=11))
        self.assertEqual(text, "[From robot_left] [source tick 11]\nobject moved\n{\"why\": \"moved\"}")
        self.assertEqual(_incoming_text(_message()).splitlines()[0], "[From robot_left]")
        self.assertEqual(_incoming_text(_message(sender="main_agent", tick=2)).splitlines()[0],
                         "[Message from the main agent] [source tick 2]")

    def test_transcript_shows_tick_and_keeps_old_messages_unchanged(self) -> None:
        payload = {"sender": "robot_left", "text": "x", "data": None, "refs": [], "tick": 9}
        entry = _exchange("received", "robot_left", "message", payload, 1.0)
        self.assertEqual(entry["tick"], 9)
        self.assertEqual(entry_heading(entry), "⇐ robot_left · message · tick 9")
        unticked = _exchange("sent", "preview", "message", {"text": "x", "refs": []}, 1.0)
        self.assertIsNone(unticked["tick"])
        self.assertEqual(entry_heading(unticked), "⇒ preview · message")

    def test_grasp_preview_reply_uses_the_snapshot_tick_of_the_request_image(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            session = Path(directory)
            image = session / "robot" / "left" / "obs" / "7" / "cam_left_wrist.jpg"
            image.parent.mkdir(parents=True)
            image.touch()
            request = GraspPreviewNode.Request(
                body="left", arm="left_arm", image=str(image.relative_to(session)), target="red cup"
            )
            self.assertEqual(_source_tick(session, request), 7)
            absolute = request.model_copy(update={"image": str(image)})
            self.assertEqual(_source_tick(session, absolute), 7)
            other = request.model_copy(update={"image": "not-a-snapshot.jpg"})
            self.assertIsNone(_source_tick(session, other))


if __name__ == "__main__":
    unittest.main()
