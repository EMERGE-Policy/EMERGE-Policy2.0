"""Run a whole grasp on the tabletop simulation with an `action_review` node, and keep what it sent.

    python tests/action_review/demo.py <output folder>

A scripted operator, connected to the review node, goes down to the block, closes on it, lifts it, carries it aside,
lets it go, closes on nothing, and pushes the block along the table. The output folder gets, for each step, the
review's text (`<n>_<action>.txt`) and image (`<n>_<action>.png`); the head camera's first and last images; and the
two nodes' logs. It runs the robot layer's own loop and the runtime's node processes, as test_node.py does.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import signal
import sys
import threading
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from conftest import ARM, BODY  # noqa: E402
from robot import RobotClient  # noqa: E402
from robot.base.simulation.loop import run_simulation  # noqa: E402
from scripted import ScriptedOperatorNode  # noqa: E402
from tabletop import TabletopDriver  # noqa: E402
from test_review import down_at  # noqa: E402

from emerge.config import init_workspace, load_config  # noqa: E402
from emerge.graph import GraphBuilder, NodeLocator, NodeRegistry  # noqa: E402
from emerge.nodes import NODE_TYPES  # noqa: E402
from emerge.runtime import RuntimeService  # noqa: E402
from emerge.storage import node_dir, open_storage  # noqa: E402

STEPS = [
    ("move_ee", {"pose": down_at(0.45, 0.0, 0.03)}),
    ("set_gripper", {"gripper": 0.0}),
    ("move_ee", {"pose": down_at(0.45, 0.0, 0.15)}),
    ("move_ee", {"pose": down_at(0.35, 0.08, 0.15)}),
    ("set_gripper", {"gripper": 1.0}),
    ("set_gripper", {"gripper": 0.0}),
    ("move_ee", {"pose": down_at(0.25, 0.08, 0.15)}),
    ("move_ee", {"pose": down_at(0.25, 0.08, 0.03)}),
    ("move_ee", {"pose": down_at(0.35, 0.08, 0.03)}),
]


async def main(output: Path) -> None:
    shutil.rmtree(output, ignore_errors=True)
    session_dir = output / "conversation"
    session_dir.mkdir(parents=True)
    driver = TabletopDriver()
    # run_simulation gives Ctrl+C back to Python, which only the main thread may do: done here, before its thread.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    simulation = threading.Thread(target=run_simulation, args=(driver, session_dir), kwargs={"save_scene": False},
                                  daemon=True)
    simulation.start()
    while not (session_dir / "robot" / BODY / "state.json").exists():
        time.sleep(0.05)
    workspace = output / "workspace"
    init_workspace(workspace)
    storage = await open_storage(session_dir)
    await storage.create_session(uuid.uuid4().hex, title="action_review demo")
    registry = NodeRegistry()
    for cls in (*NODE_TYPES, ScriptedOperatorNode):
        registry.register(cls, NodeLocator(origin="module", module=cls.__module__))
    service = await RuntimeService.open(storage, load_config(workspace), registry)
    steps = [{"action_type": kind, "parameters": parameters} for kind, parameters in STEPS]
    graph = (
        GraphBuilder(registry)
        .add_node("operator", "scripted_operator", params={"body": BODY, "arm": ARM, "steps": steps},
                  description="grasps the red block, lifts it, lets it go, then pushes it")
        .add_node("review", "action_review", description="reviews each action of operator")
        .connect_nodes("review", "operator")
        .build()
    )
    first = RobotClient(session_dir, BODY).read_observation()["cameras"]["cam_head"]["image"]
    try:
        run = await service.start_run(graph)
        ended = {"finished", "failed", "stopped"}
        while not all(node.state in ended for node in (await service.status(run.run_id)).nodes):
            await asyncio.sleep(0.2)
        nodes = {node.node_id: node for node in (await service.status(run.run_id)).nodes}
        for node in nodes.values():
            print(f"{node.node_id}: {node.state} {node.outcome} {node.reason}")
        folder = node_dir(session_dir, run.run_id, "operator", nodes["operator"].instance_id)
        for number, entry in enumerate(json.loads((folder / "operator.json").read_text()), start=1):
            stem = f"{number}_{entry['step']['action_type']}"
            for message in entry["messages"]:
                (output / f"{stem}.txt").write_text(message["text"] + "\n")
                for image in message["images"]:
                    shutil.copyfile(image, output / f"{stem}.png")
                print(f"{stem}: review after {message['after_seconds']:.2f} s")
        for node_id in ("operator", "review"):
            log = node_dir(session_dir, run.run_id, node_id, nodes[node_id].instance_id) / "node.log"
            shutil.copyfile(log, output / f"{node_id}.node.log")
        shutil.copyfile(first, output / "cam_head_first.jpg")
        last = RobotClient(session_dir, BODY).read_observation()["cameras"]["cam_head"]["image"]
        shutil.copyfile(last, output / "cam_head_last.jpg")
        await service.end_run(run.run_id)
    finally:
        await service.aclose()
        await storage.aclose()
        driver.finished = True
        simulation.join(timeout=30)


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1]).resolve()))
