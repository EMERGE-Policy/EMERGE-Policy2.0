"""Exercise the comparison node over the real process bus and a deterministic robot driver.

Only the operating agent is replaced by a receiver. Set EMERGE_DEMO_DIR to keep its message,
the referenced image and a summary after the temporary conversation has been removed.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from PIL import Image

from emerge.config import init_workspace, load_config
from emerge.graph.builder import GraphBuilder
from emerge.graph.messages import NodeMessage
from emerge.graph.node import Node, NodeContext, Outcome
from emerge.graph.registry import NodeLocator, NodeRegistry
from emerge.nodes import NODE_TYPES
from emerge.nodes.before_after import BeforeAfterNode
from emerge.runtime import NodeView, RuntimeService
from emerge.storage import open_storage, ref_dir, session_dir
from test_action_ticks import run_example


class Receiver(Node):
    """The operating node's end of the connection, without a model or a preview request."""

    name = "robot_agent"
    outcomes = ("done",)

    async def run(self, ctx: NodeContext) -> Outcome:
        message = await anext(ctx.iter_messages())
        # Opening the image here checks that it was completely written before the message arrived.
        with Image.open(ctx.ref_dir(message.refs[0]) / "comparison.png") as image:
            image.verify()
        await ctx.set_status_snapshot(message.model_dump(mode="json"))
        return Outcome("done", "received the comparison and opened its image")


class ComparisonRuntimeTest(unittest.IsolatedAsyncioTestCase):
    async def test_comparison_reaches_the_action_sender(self) -> None:
        """Two arms act together. Only the connected sender's comparison should reach the receiver."""
        workspace = Path(self.enterContext(TemporaryDirectory())) / "workspace"
        init_workspace(workspace)
        folder = session_dir(workspace, "comparison")
        storage = await open_storage(folder)
        self.addAsyncCleanup(storage.aclose)
        await storage.create_session(folder.name)
        self.assertIn(BeforeAfterNode, NODE_TYPES)
        registry = NodeRegistry()
        for cls in (Receiver, BeforeAfterNode):
            registry.register(cls, NodeLocator(origin="module", module=cls.__module__))
        graph = GraphBuilder(registry)
        graph.add_node("pick", Receiver.name)
        graph.add_node("watch", BeforeAfterNode.name)
        graph.connect_nodes("pick", "watch")
        runtime = await RuntimeService.open(storage, load_config(workspace), registry)
        self.addAsyncCleanup(runtime.aclose)
        run = await runtime.start_run(graph.build())
        await self._wait_for_nodes(runtime, run.run_id, "running")
        await asyncio.to_thread(run_example, folder, run.run_id)
        nodes = await self._wait_for_nodes(runtime, run.run_id, "finished")
        self.assertEqual({node.node_id: node.outcome for node in nodes}, {"pick": "done", "watch": "done"})

        receiver = await runtime.node_detail(run.run_id, "pick")
        message = NodeMessage.model_validate(receiver.snapshot)
        self.assertEqual(message.sender, "watch")
        self.assertEqual(message.seq, 1)
        self.assertTrue(message.text.strip())
        if message.data is None:
            self.fail("the comparison message is missing the measurements")
        self.assertEqual((message.data["before_tick"], message.data["after_tick"]), (0, 3))
        self.assertEqual(message.data["arm"], "left_arm")
        self.assertAlmostEqual(message.data["distance_cm"], 12.0, places=2)
        self.assertEqual(message.data["grip"], "possible contact")
        self.assertAlmostEqual(message.data["target_error_cm"], 0.0)
        self.assertIn("foreground shift (+120, +0) px", message.text)
        self.assertEqual(len(message.refs), 1)
        ref = message.refs[0]
        self.assertEqual(ref.producer, message.sender)
        self.assertEqual(ref.producer_instance, (await runtime.node_detail(run.run_id, "watch")).node.instance_id)
        await runtime.end_run(run.run_id)

        if directory := os.environ.get("EMERGE_DEMO_DIR"):
            output = Path(directory)
            output.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ref_dir(folder, run.run_id, ref) / "comparison.png", output / "comparison.png")
            (output / "message.json").write_text(message.model_dump_json(indent=2) + "\n", encoding="utf-8")
            lines = [
                "EMERGE runtime | deterministic driver and scripted receiver",
                f"Run {run.run_id}",
                *(f"{node.instance_id}  {node.state}  {node.outcome}  {node.reason}" for node in nodes),
                f"{message.sender} -> pick  seq={message.seq}  content_time={message.content_time}",
                message.text,
            ]
            (output / "summary.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")

    async def _wait_for_nodes(
        self, runtime: RuntimeService, run_id: str, state: Literal["running", "finished"]
    ) -> tuple[NodeView, ...]:
        """Wait for the actual process state, surfacing startup errors before the timeout."""
        async with asyncio.timeout(45):
            while True:
                nodes = (await runtime.status(run_id)).nodes
                for node in nodes:
                    self.assertNotIn(node.state, {"failed", "stopped", "skipped"}, node)
                if all(node.state == state for node in nodes):
                    return nodes
                await asyncio.sleep(0.05)
