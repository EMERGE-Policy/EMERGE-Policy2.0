"""Exercise window input through the real graph, node processes and model request builder."""

from __future__ import annotations

import asyncio
import json
import tempfile
import threading
import unittest
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from PIL import Image
from pydantic import ValidationError

from emerge.application import load_registry
from emerge.config import load_config
from emerge.exceptions import NodeError
from emerge.graph import GraphBuilder, Node, NodeContext, NodeLocator, NodeMessage, Outcome, Ref
from emerge.runtime.service import RuntimeService
from emerge.storage import open_storage
from emerge.storage.artifacts import node_log_file, trace_file
from robot.base.protocol.fileio import write_json
from robot.base.protocol.paths import body_dir, body_path, image_path, robot_dir
from robot.base.protocol.snapshots import Camera, Observation, Snapshot, State, publish


class ObservationSource(Node):
    name = "window_test_source"
    outcomes = ("done",)

    async def run(self, ctx: NodeContext) -> Outcome:
        with unittest.TestCase().assertRaisesRegex(NodeError, "non-negative integer"):
            await ctx.send_message("operator", text="invalid", tick=-1)
        with unittest.TestCase().assertRaisesRegex(NodeError, "not connected"):
            await ctx.send_message("preview", text="unconnected", tick=18)

        ref = Ref(producer=ctx.node_id, producer_instance=ctx.instance_id, folder="observations", key="18")
        folder = ctx.ref_dir(ref)
        folder.mkdir(parents=True)
        Image.new("RGB", (8, 8), "blue").save(folder / "fixture.png")
        await ctx.send_message("operator", text="Recent observation", data={"body": "bench"}, refs=[ref], tick=18)
        await ctx.send_message("operator", text="Delayed observation", tick=0)
        await ctx.send_message("operator", text="Plain handoff")
        return Outcome("done")


class ScriptedModel(ThreadingHTTPServer):
    def __init__(self, image: str) -> None:
        self.requests: list[list[dict[str, Any]]] = []
        self.image = image
        super().__init__(("127.0.0.1", 0), ModelHandler)


class ModelHandler(BaseHTTPRequestHandler):
    server: ScriptedModel

    def do_POST(self) -> None:
        messages = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["messages"]
        self.server.requests.append(messages)
        tools_seen = {message["tool_call_id"] for message in messages if message["role"] == "tool"}
        name, arguments = "", {}
        if "call_send_to_node" not in tools_seen:
            name = "send_to_node"
            arguments = {
                "node": "preview",
                "request": {"body": "bench", "arm": "left", "target": "cube", "image": self.server.image},
                "tick": 0,
            }
        elif "call_finish" not in tools_seen:
            if any(
                isinstance(message["content"], str) and message["content"].startswith("[From preview]\n")
                for message in messages
                if message["role"] == "user"
            ):
                name, arguments = "finish", {"outcome": "success", "reason": "received preview reply"}
            elif "call_wait_for_message" not in tools_seen:
                name, arguments = "wait_for_message", {"seconds": 3}

        delta: dict[str, Any] = {"role": "assistant"}
        if name:
            delta["tool_calls"] = [{
                "index": 0, "id": f"call_{name}", "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }]
        else:
            delta["content"] = "Done."
        chunk = {
            "id": "window-test", "model": "scripted", "created": 0, "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": delta, "finish_reason": "tool_calls" if name else "stop"}],
        }
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode())

    def log_message(self, format: str, *args: object) -> None:
        pass


@asynccontextmanager
async def scripted_model(image: str) -> AsyncIterator[ScriptedModel]:
    with ScriptedModel(image) as model:
        thread = threading.Thread(target=model.serve_forever, daemon=True)
        thread.start()
        try:
            yield model
        finally:
            await asyncio.to_thread(model.shutdown)
            thread.join()


class MessageTickTests(unittest.TestCase):
    def test_old_message_and_json_round_trip(self) -> None:
        old = '{"sender":"source","seq":1,"timestamp":12.5,"content_time":2}'
        legacy = NodeMessage.model_validate_json(old)
        self.assertIsNone(legacy.tick)
        tagged = NodeMessage.model_validate({**legacy.model_dump(), "tick": 0})
        self.assertEqual(NodeMessage.model_validate_json(tagged.model_dump_json()), tagged)

    def test_tick_requires_non_negative_integer(self) -> None:
        for invalid in (-1, True, 1.5, "18"):
            with self.subTest(tick=invalid), self.assertRaises(ValidationError):
                NodeMessage(sender="source", seq=1, timestamp=12.5, content_time=2, tick=invalid)


class WindowInputTests(unittest.IsolatedAsyncioTestCase):
    async def test_queued_and_live_observations_reach_robot_agent(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp).resolve()
            session = workspace / "session"
            body = body_dir(robot_dir(session), "bench")
            write_json(body_path(body), {"arms": {}, "actions": {}, "cameras": {"wrist": "test camera"}, "grippers": {}})
            for tick in (4, 19):
                path = image_path(body, tick, "wrist")
                path.parent.mkdir(parents=True)
                Image.new("RGB", (8, 8), "red").save(path)
                camera = Camera(path.relative_to(session).as_posix(), None, [], [])
                publish(body, Snapshot(State(tick, {}), Observation(tick, {"wrist": camera})))

            async with scripted_model(image_path(body, 4, "wrist").relative_to(session).as_posix()) as model:
                write_json(workspace / "config.json", {
                    "providers": {"openai": {"base_url": f"http://127.0.0.1:{model.server_port}/v1", "api_key": "test"}},
                    "model": {"provider": "openai", "api_mode": "chat_completions", "name": "scripted",
                              "limit": {"context": 100000, "output": 20000}},
                    "agent": {"max_retries": 0, "limits": {"max_iterations": 6}},
                    "runtime": {"stop_timeout": 2},
                })
                config = load_config(workspace)
                registry = load_registry(config, session)
                registry.register(ObservationSource, NodeLocator(origin="module", module=__name__))
                graph = (GraphBuilder(registry)
                         .add_node("source", ObservationSource.name)
                         .add_node("operator", "robot_agent", after=("source",),
                                   params={"body": "bench", "task": "Inspect the messages."})
                         .add_node("preview", "grasp_preview")
                         .connect_nodes("source", "operator")
                         .connect_nodes("operator", "preview")
                         .build())

                storage = await open_storage(session)
                runtime = await RuntimeService.open(storage, config, registry)
                try:
                    await storage.create_session("window-input")
                    run = await runtime.start_run(graph)
                    async with asyncio.timeout(20):
                        while (status := await runtime.status(run.run_id)).run.status != "idle":
                            await asyncio.sleep(0.025)
                    self.assertEqual({node.node_id: node.outcome for node in status.nodes},
                                     {"source": "done", "operator": "success", "preview": "done"}, status.nodes)
                    queued = await storage.queued_node_messages(run.run_id, include_delivered=True)
                    self.assertEqual([(row.seq, row.message.tick, row.delivered) for row in queued],
                                     [(1, 18, True), (2, 0, True), (3, None, True)])
                    self.assertLess(queued[0].message.content_time, queued[1].message.content_time)
                finally:
                    await runtime.aclose()
                    await storage.aclose()

            first = model.requests[0]
            image_message, delayed_message, plain_message = first[-3:]
            parts = image_message["content"]
            self.assertEqual(parts[0]["text"],
                             '[From source]\nObservation tick: 18\nRecent observation\n{"body": "bench"}')
            self.assertEqual(parts[1]["type"], "image_url")
            self.assertEqual(delayed_message["content"], "[From source]\nObservation tick: 0\nDelayed observation")
            self.assertEqual(plain_message["content"], "[From source]\nPlain handoff")

            final = model.requests[-1]
            preview_index = next(index for index, message in enumerate(final) if message["role"] == "user"
                                 and str(message["content"]).startswith("[From preview]\n"))
            self.assertEqual(final[preview_index - 1]["role"], "tool")
            self.assertIn("Observation tick: 4", final[preview_index]["content"])
            self.assertIn("has no arm 'left'", final[preview_index]["content"])

            events = [json.loads(line) for line in trace_file(session, run.run_id).read_text().splitlines()]
            deliveries = [event for event in events if event["type"] == "node.message"]
            self.assertEqual([event["payload"]["tick"] for event in deliveries if event["node_id"] == "preview"], [0])
            operator = next(node for node in status.nodes if node.node_id == "operator")
            log = node_log_file(session, run.run_id, "operator", operator.instance_id).read_text()
            for tick in (18, 0, 4):
                self.assertIn(f"\n    tick: {tick}\n", log)
