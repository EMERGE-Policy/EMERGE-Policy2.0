"""Run the simulator loop, robot client and registered comparison node with a scripted driver and bus."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import numpy as np
from PIL import Image


def test_node(tmp_path: Path) -> None:
    # Keep the Windows-only substitutes for POSIX file operations inside this test process.
    subprocess.run([sys.executable, str(Path(__file__).resolve()), str(tmp_path)],
                   cwd=Path(__file__).resolve().parents[1], check=True, timeout=60)


async def exercise(folder: Path) -> None:
    if sys.platform == "win32":
        # No concurrent edits: the driver waits for the writer to go quiet between submissions.
        sys.modules["fcntl"] = Mock()
        os.fchmod = Mock()

    from robot import ActionSpec, RobotClient, RobotDriver
    from robot.base.protocol.manifest import Body, Manifest
    from robot.base.simulation.loop import _Simulation

    from emerge.application import load_registry
    from emerge.config import WorkspaceConfig
    from emerge.graph.messages import Ref
    from emerge.graph.spec import graph_from_graph_spec, loads_graph_spec
    from emerge.runtime.bus import Kind
    from emerge.runtime.context import RuntimeNodeContext
    from emerge.runtime.process import NodeLaunch, load_node_class

    config = json.loads(Path("emerge/workspace_template/config.json").read_text(encoding="utf-8"))
    registry = load_registry(WorkspaceConfig.model_validate(config), folder)
    spec = loads_graph_spec(Path("docs/before-after.graph.json").read_text(encoding="utf-8"))
    graph = graph_from_graph_spec(spec, registry)
    assert graph.peers_of("pick") == ("review",)
    entry = registry.require_entry("before_after")
    peers = [dict(node=name, type="robot_agent", state="running") for name in ("pick", "place")]
    params = dict(spec.nodes["review"].params)
    launch = NodeLaunch("run", "review", "review@v1", entry.name, entry.locator.to_dict(), params,
                        "Compare actions", peers, str(folder), str(folder), config, paused=True)
    sent = []

    def reply(message: dict[str, Any]) -> None:
        assert message["kind"] == Kind.SEND
        sent.append(message)
        result = dict(sender="review", seq=len(sent), timestamp=1.0, content_time=len(sent),
                      text=message["text"], refs=message["refs"], data=message["data"])
        ctx.receive(dict(kind=Kind.REPLY, req=message["req"], ok=True, result=result))

    ctx = RuntimeNodeContext(launch, reply)
    cls = load_node_class(launch.node_type, launch.locator)
    assert cls is entry.cls
    ctx.bind(cls)
    node = cls(cls.Params.model_validate(launch.params))
    driver = Mock(spec=RobotDriver)
    driver.manifest.return_value = Manifest({"left": Body("left", ("arm",), ("cam_head",))})
    driver.arms.return_value = {"arm": "arm"}
    driver.cameras.return_value = {"cam_head": "fixed"}
    driver.actions.return_value = {"move_ee": ActionSpec("move", ("pose",))}
    driver.gripper.return_value = []
    driver.get_joint_positions.return_value = [0.0]
    driver.get_ee_pose.return_value = [0, 0, 1, 1, 0, 0, 0]
    driver.get_gripper.return_value = 1
    rgb = np.zeros((120, 160, 3), dtype=np.uint8)
    rgb[55:65, 75:85] = 200
    driver.get_images.return_value = {"cam_head": rgb}
    driver.get_depths.return_value = {"cam_head": np.ones((120, 160))}
    driver.get_intrinsics.return_value = [[200, 0, 80], [0, 200, 60], [0, 0, 1]]
    driver.get_extrinsics.return_value = np.eye(4)
    driver.get_extra.return_value = {}
    driver.get_score.return_value = driver.get_steps.return_value = 0
    driver.get_end_reason.return_value = driver.get_step_limit.return_value = None
    driver.is_success.return_value = False
    simulation = _Simulation(driver, folder, 0.01, 95, False, False)
    try:
        assert simulation.writer.quiet.wait(5)
        await node.setup(ctx)
        task = asyncio.create_task(node.run(ctx))
        await asyncio.sleep(0)
        ids = []
        # Two ticks per action and several submissions while the observer is paused.
        for index, (run, sender) in enumerate([("old", "pick"), ("run", "other"), ("run", "pick"), ("run", "place")]):
            robot = RobotClient(folder, "left", run, sender)
            pose = [(index + 1) * 0.01, 0, 1, 1, 0, 0, 0]
            params = {"pose": pose, "gripper": 0}
            ids.append(robot.send_action({"arm": {"action_type": "move_ee", "parameters": params}})["arm"])
            driver.execute_action.side_effect = [{}, {"arm": "done"}]
            assert simulation._step()
            driver.get_ee_pose.return_value = pose
            driver.get_gripper.return_value = 0.25
            assert simulation._step()
            assert simulation.writer.quiet.wait(5)
            assert robot.read_action("arm")["node"] == sender
        assert not sent
        ctx.receive(dict(kind=Kind.CONTROL, op="resume"))
        async with asyncio.timeout(8):
            while len(sent) < 2:
                if task.done():
                    raise AssertionError(task.result())
                await asyncio.sleep(0.02)
        await asyncio.sleep(0.22)
        assert [m["to"] for m in sent] == ["pick", "place"]
        assert [m["data"]["action_id"] for m in sent] == ids[2:]
        assert [(m["data"]["before"], m["data"]["after"]) for m in sent] == [(4, 6), (6, 8)]
        for message in sent:
            assert "1.00 cm" in message["text"] and "Pose error 0.00 cm" in message["text"]
            assert "initial grasp point" in message["text"]
            ref = Ref.model_validate(message["refs"][0])
            with Image.open(ctx.ref_dir(ref) / "comparison.png") as image:
                image.verify()

        # A missing camera file should produce a diagnostic, never a stale image.
        (folder / "robot/left/obs/8/cam_head.jpg").unlink()
        robot.send_action({"arm": {"action_type": "move_ee", "parameters": params}})
        driver.execute_action.side_effect = [{"arm": "done"}]
        assert simulation._step()
        assert simulation.writer.quiet.wait(5)
        async with asyncio.timeout(5):
            while len(sent) < 3:
                await asyncio.sleep(0.02)
        assert "unavailable" in sent[2]["text"] and not sent[2]["refs"]
        ctx.receive(dict(kind=Kind.PEERS, peers=[dict(p, state="ended") for p in peers]))
        assert (await asyncio.wait_for(task, 2)).name == "done"
    finally:
        simulation.close()
        await ctx.aclose()


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    asyncio.run(exercise(Path(sys.argv[1])))
