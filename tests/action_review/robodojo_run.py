"""Check the `action_review` node on the real RoboDojo simulation (Isaac Sim), and keep what it sent.

    python tests/action_review/robodojo_run.py <output folder> [--task stack_blocks] [--layout 0] [--body left]

Needs the README's environment and a GPU (CUDA_VISIBLE_DEVICES picks it); RoboDojo takes minutes to start. It records
a RoboDojo launch for a new conversation under the output folder and starts its simulation as the front ends do
(`SimulationProcess`), then runs a graph of two nodes in the real runtime: a `table_grasp_operator`
(table_grasp.py), which grasps an object off the table with one arm, lifts it, moves it aside and lets it go,
connected to an `action_review`. The output folder gets, for each action, the review's text (`<n>_<action>.txt`)
and image (`<n>_<action>.png`); the object the operator found and what it sent (`operator.json`); the head camera's
first and last images; and the nodes' logs and the simulation's.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from robot import RobotClient  # noqa: E402
from robot.base.frontend.launch import Launch, SimulationProcess, record_launch  # noqa: E402
from robot.base.protocol.paths import log_path, robot_dir  # noqa: E402
from table_grasp import TableGraspOperatorNode  # noqa: E402

from emerge.config import init_workspace, load_config  # noqa: E402
from emerge.graph import GraphBuilder, NodeLocator, NodeRegistry  # noqa: E402
from emerge.nodes import NODE_TYPES  # noqa: E402
from emerge.runtime import RuntimeService  # noqa: E402
from emerge.storage import node_dir, open_storage  # noqa: E402

# How long RoboDojo may take to publish its first snapshot, and the whole run of the nodes, in seconds.
START_TIMEOUT = 20 * 60
RUN_TIMEOUT = 30 * 60
ENDED = {"finished", "failed", "stopped", "skipped"}


async def main(output: Path, task: str, layout: int, body: str) -> None:
    shutil.rmtree(output, ignore_errors=True)
    session_dir = output / "conversation"
    session_dir.mkdir(parents=True)
    record_launch(session_dir, Launch("robodojo", {"task": task, "layout_id": layout}))
    simulation = SimulationProcess(session_dir, Launch("robodojo", {"task": task, "layout_id": layout}))
    try:
        started = time.monotonic()
        while simulation.status.phase == "starting":
            if time.monotonic() - started > START_TIMEOUT:
                raise RuntimeError(f"RoboDojo did not publish a snapshot in {START_TIMEOUT} s")
            await asyncio.sleep(5)
        if simulation.status.phase == "exited":
            code = simulation.status.exit_code
            raise RuntimeError(f"RoboDojo exited with {code}; see {log_path(robot_dir(session_dir))}")
        print(f"RoboDojo running after {time.monotonic() - started:.0f} s, tick {simulation.tick}", flush=True)
        robot = RobotClient(session_dir, body)
        arm = next(iter(robot.read_body()["arms"]))
        first = robot.read_observation()["cameras"]["cam_head"]["image"]
        shutil.copyfile(first, output / "cam_head_first.jpg")
        await _run_graph(output, session_dir, body, arm)
        shutil.copyfile(robot.read_observation()["cameras"]["cam_head"]["image"], output / "cam_head_last.jpg")
    finally:
        print(f"simulation stopped with {simulation.stop()}", flush=True)
        shutil.copyfile(log_path(robot_dir(session_dir)), output / "simulation.log")


async def _run_graph(output: Path, session_dir: Path, body: str, arm: str) -> None:
    workspace = output / "workspace"
    init_workspace(workspace)
    storage = await open_storage(session_dir)
    await storage.create_session(uuid.uuid4().hex, title="action_review on RoboDojo")
    registry = NodeRegistry()
    for cls in (*NODE_TYPES, TableGraspOperatorNode):
        registry.register(cls, NodeLocator(origin="module", module=cls.__module__))
    service = await RuntimeService.open(storage, load_config(workspace), registry)
    graph = (
        GraphBuilder(registry)
        .add_node("operator", "table_grasp_operator", params={"body": body, "arm": arm},
                  description=f"grasps an object off the table with {arm}, lifts it, moves it aside, lets it go")
        .add_node("review", "action_review", description="reviews each action of operator")
        .connect_nodes("review", "operator")
        .build()
    )
    try:
        run = await service.start_run(graph)
        started = time.monotonic()
        while True:
            status = await service.status(run.run_id)
            if all(node.state in ENDED for node in status.nodes):
                break
            if time.monotonic() - started > RUN_TIMEOUT:
                raise RuntimeError(f"the nodes did not end in {RUN_TIMEOUT} s")
            await asyncio.sleep(1)
        nodes = {node.node_id: node for node in status.nodes}
        for node in nodes.values():
            print(f"{node.node_id}: {node.state} {node.outcome} {node.reason} {node.error or ''}", flush=True)
        for node_id, node in nodes.items():
            folder = node_dir(session_dir, run.run_id, node_id, node.instance_id)
            shutil.copyfile(folder / "node.log", output / f"{node_id}.node.log")
        record = json.loads((node_dir(session_dir, run.run_id, "operator", nodes["operator"].instance_id)
                             / "operator.json").read_text())
        (output / "operator.json").write_text(json.dumps(record, indent=2, ensure_ascii=False))
        for number, step in enumerate(record["steps"], start=1):
            stem = f"{number}_{step['action']['action_type']}"
            for message in step["messages"]:
                (output / f"{stem}.txt").write_text(message["text"] + "\n")
                for image in message["images"]:
                    shutil.copyfile(image, output / f"{stem}.png")
                print(f"{stem}: {step['action']['status']}, review after {message['after_seconds']:.2f} s", flush=True)
        await service.end_run(run.run_id)
    finally:
        await service.aclose()
        await storage.aclose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    parser.add_argument("--task", default="stack_blocks")
    parser.add_argument("--layout", type=int, default=0)
    parser.add_argument("--body", default="left")
    args = parser.parse_args()
    asyncio.run(main(args.output.resolve(), args.task, args.layout, args.body))
