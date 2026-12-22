"""Replay the two report cases through the built-in robot_agent and action_comparison in separate processes.

Run from the repository root with `python -m tests.replay_action_comparison`. Only the driver and model are
scripted. The local Chat Completions endpoint sees the actual messages and PNGs delivered to the model.
"""

from __future__ import annotations

import asyncio
import base64
import json
from contextlib import aclosing
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from threading import Thread
from typing import Any

from PIL import Image

from emerge.application import load_registry
from emerge.config import WorkspaceConfig
from emerge.graph.spec import graph_from_graph_spec, loads_graph_spec
from emerge.runtime.service import RuntimeService
from emerge.storage.base import open_storage
from tests.test_action_comparison import _simulation

# The first command stops a centimetre short. The second closes on air.
_COMMANDS = (
    {"action_type": "move_ee", "parameters": {"pose": [0.05, 0, 0.8, 1, 0, 0, 0], "gripper": 0}},
    {"action_type": "set_gripper", "parameters": {"gripper": 0}},
)


class _Server(HTTPServer):
    comparisons: list[list[dict[str, Any]]]


class _Model(BaseHTTPRequestHandler):
    """Send each action once, waiting for its automatic comparison before continuing."""

    server: _Server

    def do_POST(self) -> None:
        messages = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["messages"]
        calls = [call["function"]["name"] for message in messages for call in message.get("tool_calls", [])]
        comparisons = [
            message["content"] for message in messages
            if message["role"] == "user" and isinstance(message["content"], list)
            and message["content"][0].get("text", "").startswith("[From review]")
        ]
        delta: dict[str, Any] = {"role": "assistant"}
        args: dict[str, Any]
        if "finish" in calls or len(calls) >= 10:
            delta["content"] = "Done."
        else:
            sent = calls.count("send_action")
            if len(comparisons) < sent:
                name, args = "wait_for_message", {"seconds": 1}
            elif sent == len(_COMMANDS):
                self.server.comparisons = comparisons
                name, args = "finish", {"outcome": "success", "reason": "Received both comparisons."}
            else:
                name, args = "send_action", {"body": "left", "actions": {"arm": _COMMANDS[sent]}}
            delta["tool_calls"] = [{
                "index": 0, "id": f"call_{len(calls)}", "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }]
        choice = {"index": 0, "delta": delta, "finish_reason": "stop" if "content" in delta else "tool_calls"}
        chunk = {"id": "replay", "model": "local", "created": 1, "object": "chat.completion.chunk", "choices": [choice]}
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode())


async def _replay(folder: Path, out: Path, server: _Server, follows: bool) -> None:
    """Load the documented graph and check the model's input, including the contents behind the refs."""
    config = WorkspaceConfig.model_validate({
        "providers": {"openai": {"base_url": f"http://127.0.0.1:{server.server_port}/v1", "api_key": "local"}},
        "model": {"provider": "openai", "api_mode": "chat_completions", "name": "local",
                  "limit": {"context": 1000000, "output": 64000}},
        "agent": {"max_retries": 0},
    })
    config._workspace = folder
    example = Path("docs/action-comparison.md").read_text(encoding="utf-8").split("```json")[1].split("```")[0]
    registry = load_registry(config, folder)
    graph = graph_from_graph_spec(loads_graph_spec(example), registry)
    sim = _simulation(folder, follows=follows)
    try:
        if not sim.writer.quiet.wait(5):
            raise TimeoutError("first snapshot")
        async with aclosing(await open_storage(folder)) as storage:
            await storage.create_session("replay")
            async with aclosing(await RuntimeService.open(storage, config, registry)) as runtime:
                run = await runtime.start_run(graph)
                async with asyncio.timeout(30):
                    while (report := await runtime.status(run.run_id)).run.status != "idle":
                        if sim.writer.quiet.is_set():
                            sim._step()
                        await asyncio.sleep(0.02)
                if {node.node_id: node.outcome for node in report.nodes} != {"pick": "success", "review": "done"}:
                    raise AssertionError(report.nodes)
                await runtime.end_run(run.run_id)
    finally:
        sim.close()
    case = "follow" if follows else "still"
    expected = (
        (case, "ticks 0 -> 3", "patch moved 80.0 px" if follows else "patch moved 0.0 px"),
        (f"{case}-close", "ticks 3 -> 4", "likely empty"),
    )
    for parts, (name, ticks, phrase) in zip(server.comparisons, expected, strict=True):
        text = parts[0]["text"]
        if ticks not in text or phrase not in text:
            raise AssertionError(text)
        (url,) = [part["image_url"]["url"] for part in parts if part["type"] == "image_url"]
        if not url.startswith("data:image/png;base64,"):
            raise AssertionError("expected a comparison PNG")
        png = base64.b64decode(url.split(",")[1], validate=True)
        with Image.open(BytesIO(png), formats=["PNG"]) as image:
            image.verify()
        (out / f"{name}.png").write_bytes(png)
        print(name, text)


if __name__ == "__main__":
    output = Path(mkdtemp(prefix="comparisons-"))
    for follow in (True, False):
        with TemporaryDirectory() as session, _Server(("127.0.0.1", 0), _Model) as model:
            thread = Thread(target=model.serve_forever, daemon=True)
            thread.start()
            try:
                asyncio.run(_replay(Path(session).resolve(), output, model, follow))
            finally:
                model.shutdown()
                thread.join()
    print(output)
