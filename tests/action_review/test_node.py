"""The `action_review` node in a run: real node processes, the bus, connections and refs, over the tabletop simulation.

Two scripted operators act on the one arm in turn. The first, `stranger`, is not connected to the review node: its
actions are not reviewed. The second, `operator`, is: after each of its actions a review comes back to it unasked,
text and image, while it holds the arm. The review node ends with done once `operator`, the one node connected to
it, has ended.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from pathlib import Path

from conftest import ARM, BODY, Simulation
from robot import RobotClient
from scripted import ScriptedOperatorNode
from test_review import down_at

from emerge.config import init_workspace, load_config
from emerge.graph import GraphBuilder, NodeLocator, NodeRegistry
from emerge.nodes import NODE_TYPES
from emerge.runtime import RuntimeService
from emerge.storage import node_dir, open_storage

ENDED = {"finished", "failed", "stopped", "skipped"}


def test_reviews_reach_the_connected_operator_only(simulation: Simulation, tmp_path: Path) -> None:
    asyncio.run(_run(simulation, tmp_path))


async def _run(simulation: Simulation, tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    init_workspace(workspace)
    config = load_config(workspace)
    session_dir = simulation.session_dir
    storage = await open_storage(session_dir)
    await storage.create_session(uuid.uuid4().hex, title="action_review")
    registry = NodeRegistry()
    for cls in (*NODE_TYPES, ScriptedOperatorNode):
        registry.register(cls, NodeLocator(origin="module", module=cls.__module__))
    service = await RuntimeService.open(storage, config, registry)
    stranger = [{"action_type": "move_ee", "parameters": {"pose": down_at(0.40, 0.0, 0.25)}}]
    operator = [
        {"action_type": "move_ee", "parameters": {"pose": down_at(0.45, 0.0, 0.03)}},
        {"action_type": "set_gripper", "parameters": {"gripper": 0.0}},
        {"action_type": "move_ee", "parameters": {"pose": down_at(0.45, 0.0, 0.15)}},
    ]
    graph = (
        GraphBuilder(registry)
        .add_node("stranger", "scripted_operator", params={"body": BODY, "arm": ARM, "steps": stranger, "wait": 2})
        .add_node("operator", "scripted_operator", params={"body": BODY, "arm": ARM, "steps": operator},
                  after=["stranger"])
        .add_node("review", "action_review")
        .connect_nodes("review", "operator")
        .build()
    )
    try:
        run = await service.start_run(graph)
        deadline = time.monotonic() + 120
        while True:
            status = await service.status(run.run_id)
            if all(node.state in ENDED for node in status.nodes):
                break
            assert time.monotonic() < deadline, [(node.node_id, node.state) for node in status.nodes]
            await asyncio.sleep(0.2)
        nodes = {node.node_id: node for node in status.nodes}
        assert (nodes["stranger"].state, nodes["stranger"].outcome) == ("finished", "failure")
        assert (nodes["operator"].state, nodes["operator"].outcome) == ("finished", "success"), nodes["operator"]
        assert (nodes["review"].state, nodes["review"].outcome) == ("finished", "done"), nodes["review"]
        assert nodes["review"].reason.startswith("reviewed 3 action(s)")

        def record(node_id: str) -> list[dict]:
            folder = node_dir(session_dir, run.run_id, node_id, nodes[node_id].instance_id)
            return json.loads((folder / "operator.json").read_text())

        assert [entry["messages"] for entry in record("stranger")] == [[]]
        steps = record("operator")
        for entry in steps:
            [message] = entry["messages"]
            assert message["sender"] == "review"
            assert message["after_seconds"] < 5
            [image] = message["images"]
            assert Path(image).name == "review.png"
            assert Path(image).parent.name == entry["action"]["id"]
        texts = [entry["messages"][0]["text"] for entry in steps]
        # From where the stranger left it, [0.40, 0, 0.25], down to the block: 22 cm forward and 5 cm up (+x).
        assert "moved 22.6 cm: 22.0 forward, 0.0 left, 5.0 up" in texts[0]
        assert "on something about 4.0 cm across" in texts[1]
        assert "something left" in texts[2] and "something came" in texts[2]
        # The review node's log shows each review it sent.
        log = (node_dir(session_dir, run.run_id, "review", nodes["review"].instance_id) / "node.log").read_text()
        assert log.count("⇒ operator") == 3, log
        # Every action records who sent it.
        assert RobotClient(session_dir, BODY).read_action(ARM)["node"] == "operator"
        await service.end_run(run.run_id)
    finally:
        await service.aclose()
        await storage.aclose()
