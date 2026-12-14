"""Check graph wiring, incremental history reads and delivery with the same fixture as the demo."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from emerge.exceptions import NodeError
from emerge.graph.registry import NodeLocator, NodeRegistry
from emerge.graph.spec import graph_from_graph_spec, loads_graph_spec
from emerge.nodes import NODE_TYPES, ActionReviewNode
from emerge.nodes.action_review.node import _read_endings
from robot.base.protocol.fileio import write_json
from robot.base.protocol.paths import body_dir, body_path, history_path, robot_dir
from tests.replay_action_review import _Context, replay


class ReviewNodeTest(unittest.IsolatedAsyncioTestCase):
    """One conversation, one body and one operator. No model or live robot is used."""

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.body = body_dir(robot_dir(self.root), "left")
        self.path = history_path(self.body)
        self.record = {"id": "a1", "run": "demo", "node": "operate", "arm": "left_arm", "action_type": "stay",
                       "parameters": {}, "status": "completed", "before_tick": 0, "after_tick": 3}

    def test_readme_graph(self) -> None:
        registry = NodeRegistry()
        for cls in NODE_TYPES:
            registry.register(cls, NodeLocator(origin="module", module=cls.__module__))
        readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
        example = readme.split("### 3. ")[1].split("```json")[1].split("```")[0]
        graph_from_graph_spec(loads_graph_spec(example), registry)
        self.assertFalse(registry.require_entry("action_review").acts_on_environment)

    def test_tail_waits_for_newline_and_does_not_repeat(self) -> None:
        self.assertEqual(_read_endings(self.path, 0, "demo", {"operate"}), (0, []))
        self.body.mkdir(parents=True)
        line = json.dumps(self.record).encode()
        self.path.write_bytes(line + b"\n" + line[:30])
        offset, records = _read_endings(self.path, 0, "demo", {"operate"})
        self.assertEqual((offset, records), (len(line) + 1, [self.record]))
        with self.path.open("ab") as stream:
            stream.write(line[30:] + b"\n")
        offset, records = _read_endings(self.path, offset, "demo", {"operate"})
        self.assertEqual(records, [self.record])
        self.assertEqual(_read_endings(self.path, offset, "demo", {"operate"}), (offset, []))

    def test_skip_other_runs_peers_and_unpaired_endings(self) -> None:
        self.body.mkdir(parents=True)
        rows = [None, {"node": "operate", "run": "demo"}, {**self.record, "node": "other"},
                {**self.record, "run": "previous"}, {**self.record, "after_tick": 0}, self.record]
        self.path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        _, records = _read_endings(self.path, 0, "demo", {"operate"})
        self.assertEqual(records, [self.record])

    async def test_missing_snapshot_and_disconnection(self) -> None:
        write_json(body_path(self.body), {"arms": {"left_arm": "arm"}, "actions": {"stay": "wait"}})
        self.path.write_text(json.dumps(self.record) + "\n", encoding="utf-8")
        ctx = _Context(self.root)
        ctx.wait_for_run_permission = AsyncMock(side_effect=[True, True, False])
        ctx.send_message = AsyncMock(side_effect=NodeError("operator ended"))
        node = ActionReviewNode(ActionReviewNode.Params(body="left"))
        outcome = await node.run(ctx)
        self.assertEqual(outcome.name, "done")
        ctx.send_message.assert_awaited_once()
        self.assertIn("missing snapshot", ctx.send_message.await_args.kwargs["text"])
        self.assertEqual(ctx.send_message.await_args.kwargs["refs"], [])

    async def test_unconnected_node_exits(self) -> None:
        write_json(body_path(self.body), {"arms": {}, "actions": {}})
        ctx = _Context(self.root)
        ctx.peers = tuple
        node = ActionReviewNode(ActionReviewNode.Params(body="left"))
        self.assertEqual((await node.run(ctx)).name, "done")
        self.assertFalse(ctx.messages)

    async def test_two_actions_and_image_refs(self) -> None:
        await replay(self.root)
        records = json.loads((self.root / "messages.json").read_text(encoding="utf-8"))
        self.assertEqual([record["to"] for record in records], ["operate", "operate"])
        self.assertNotEqual(records[0]["refs"], records[1]["refs"])
