"""Offline regression tests and reproducible synthetic examples. No simulator, API key or weights required."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import cv2
import numpy as np
import pytest

from emerge.application import load_registry
from emerge.config import init_workspace, load_config
from emerge.graph.edge import Connection
from emerge.graph.graph import Graph, NodeSpec
from emerge.graph.messages import Peer
from emerge.graph.node import NodeContext
from emerge.nodes import NODE_TYPES, BeforeAfterNode
from emerge.nodes.before_after.compare import compare, difference
from emerge.nodes.before_after.vision import View, estimate
from emerge.runtime.service import RuntimeService
from emerge.storage.sqlite import SqliteStorage
from robot import ActionSpec, RobotClient, RobotDriver
from robot.base.protocol.actions import Action
from robot.base.protocol.fileio import read_json, write_json
from robot.base.protocol.frames import pose_matrix
from robot.base.protocol.manifest import Body, Manifest
from robot.base.protocol.paths import completed_path, observation_path
from robot.base.simulation.loop import _Simulation

START = [-0.06, -0.025, 0.6, 1, 0, 0, 0]
END = [0.06, -0.025, 0.6, np.cos(np.pi / 12), 0, 0, np.sin(np.pi / 12)]
MOVE = {"action_type": "move_ee", "parameters": {"pose": END}}
CLOSE = {"action_type": "set_gripper", "parameters": {"gripper": 0}}


def scene(x: int | None, twin: bool = False) -> tuple[np.ndarray, np.ndarray]:
    """A coloured block against a tabletop. At 0.6 m depth, one pixel is one millimetre."""
    rgb = np.full((320, 480, 3), (216, 221, 226), np.uint8)
    depth = np.full(rgb.shape[:2], 0.74, np.float32)
    for row in range(0, 320, 40):
        cv2.line(rgb, (0, row), (479, row), (197, 205, 213))
    for col in range(0, 480, 40):
        cv2.line(rgb, (col, 0), (col, 319), (197, 205, 213))
    if x is None:
        return rgb, depth
    for u in ([x, 245] if twin else [x]):
        cv2.rectangle(rgb, (u - 23, 141), (u + 23, 187), (172, 67, 89), -1)
        depth[141:188, u - 23:u + 24] = 0.6
    return rgb, depth


def make_driver() -> Mock:
    """A mock at the simulation's hardware boundary."""
    driver = Mock(spec=RobotDriver)
    driver.manifest.return_value = Manifest({"demo": Body("demo", ("left", "right"), ("cam_head",))})
    driver.arms.return_value = {"left": "L", "right": "R"}
    driver.cameras.return_value = {"cam_head": "fixed"}
    driver.actions.return_value = {"move_ee": ActionSpec("move", ("pose",)), "set_gripper": ActionSpec("close")}
    driver.gripper.return_value = []
    driver.get_joint_positions.return_value = []
    driver.get_ee_pose.return_value = START
    driver.get_gripper.return_value = 1
    driver.get_intrinsics.return_value = np.array([[600, 0, 240], [0, 600, 160], [0, 0, 1]])
    driver.get_extrinsics.return_value = np.eye(4)
    driver.get_extra.return_value = {}
    driver.get_steps.return_value = driver.get_score.return_value = 0
    driver.get_end_reason.return_value = driver.get_step_limit.return_value = None
    driver.is_success.return_value = False
    driver.execute_action.side_effect = [{"right": "Failed: no path"}, {}, {"left": "moved"}, {"left": "closed"}]
    image, depth = scene(180)
    driver.get_images.return_value = {"cam_head": image}
    driver.get_depths.return_value = {"cam_head": depth}
    return driver


def execution(directory: Path, shift: int = 120, *, twin: bool = False, opening: float = 0.42) -> RobotClient:
    """Run the real clock, writer and clients. Two senders finish on different ticks, then one acts again."""
    driver = make_driver()
    sim = _Simulation(driver, directory, 0, 98, False, False)
    try:
        assert sim.writer.quiet.wait(5)
        left = RobotClient(directory, "demo", "run1", "pick")
        right = RobotClient(directory, "demo", "run1", "place")
        left.send_action({"left": MOVE})
        right.send_action({"right": CLOSE})
        assert sim._step() and sim._step()
        assert left.executions_since(-1) == (0, [])
        driver.get_ee_pose.return_value = END
        image, depth = scene(180 + shift, twin)
        driver.get_images.return_value = {"cam_head": image}
        driver.get_depths.return_value = {"cam_head": depth}
        assert sim._step() and sim.writer.quiet.wait(5)
        left.send_action({"left": CLOSE})
        driver.get_gripper.return_value = opening
        assert sim._step()
    finally:
        sim.close()
    return left


@pytest.mark.parametrize("visible", [True, False])
def test_dark_finger_over_coloured_table(visible: bool) -> None:
    """A closer moving finger must not be tracked as the block. Lighting changes between stops."""
    def frame(u: int, value: int) -> View:
        image, depth = scene(None)
        image[:] = (30, 65, 125)
        depth[:] = 0.63
        if visible:
            image[157:180, 189:213] = (value, value // 4, value // 2)
            depth[157:180, 189:213] = 0.61
        image[125:150, u-6:u+7] = 22
        depth[125:150, u-6:u+7] = 0.60
        return View(image, depth, np.array([[600, 0, 240], [0, 600, 160], [0, 0, 1]]), np.eye(4))

    result = estimate((frame(180, 180), frame(300, 70)), (pose_matrix(START), pose_matrix(END)), [], (1, 1))
    assert ("nearly still" if visible else "unknown") in result.note


def test_pairing_and_cursor(tmp_path: Path) -> None:
    client = execution(tmp_path)
    latest, records = client.executions_since(-1)
    assert latest == 4
    assert [(r["before_tick"], r["tick"]) for r in records] == [(0, 3), (3, 4)]
    first = records[0]["actions"]
    assert first["left"]["node"] == "pick" and first["left"]["action_type"] == "move_ee"
    assert first["right"]["node"] == "place" and first["right"]["status"] == "failed"
    assert "right" not in records[1]["actions"]
    assert client.executions_since(3) == (4, records[1:])
    write_json(completed_path(client.folder, 5), records[0])
    assert client.executions_since(4) == (4, [])
    assert Action.from_json({"run": "old", "id": "1", "action_type": "stay"}).node is None


@pytest.mark.parametrize(("shift", "expected"), [(120, "12.0 cm, similar"), (0, "nearly still"),
                                                  (35, "3.5 cm, different")])
def test_movement(tmp_path: Path, shift: int, expected: str) -> None:
    client = execution(tmp_path, shift)
    record = client.executions_since(-1)[1][0]
    path = tmp_path / "comparison.png"
    text = compare(client, record, "left", path)
    print(text)
    assert "[0 -> 3]" in text and "12.00 cm / 30.0 deg" in text and "within" in text
    assert expected in text and cv2.imread(str(path)).shape == (602, 1248, 3)
    record["actions"]["left"]["parameters"]["pose"] = START
    assert "outside" in compare(client, record, "left", tmp_path / "miss.png")
    assert difference(pose_matrix(START), pose_matrix([*START[:3], -1, 0, 0, 0])) == (0, 0)


@pytest.mark.parametrize(("opening", "hint"), [(0.19, "near empty"), (0.42, "possible contact"),
                                               (1.0, "no clear closure")])
def test_closure(tmp_path: Path, opening: float, hint: str) -> None:
    client = execution(tmp_path, opening=opening)
    first, second = client.executions_since(-1)[1]
    text = compare(client, second, "left", tmp_path / "close.png")
    print(text)
    assert hint in text
    assert "action failed" in compare(client, first, "right", tmp_path / "failed.png")


@pytest.mark.parametrize("issue", [
    "camera moved", "missing depth", "ambiguous", "no common camera", "unreadable image", "hidden",
])
def test_uncertain(tmp_path: Path, issue: str) -> None:
    client = execution(tmp_path, twin=issue == "ambiguous")
    path = observation_path(client.folder, 3)
    observation = read_json(path)
    camera = observation["cameras"]["cam_head"]
    if issue == "missing depth":
        camera["depth"] = None
    elif issue == "unreadable image":
        camera["image"] = "missing.jpg"
    elif issue == "hidden":
        np.savez(tmp_path / camera["depth"], depth=np.full((320, 480), np.nan, np.float32))
    elif issue == "camera moved":
        camera["extrinsics"][0][3] += 0.1
    elif issue == "no common camera":
        observation["cameras"].clear()
    write_json(path, observation)
    text = compare(client, client.executions_since(-1)[1][0], "left", tmp_path / "unknown.png")
    assert "12.00 cm" in text and "unknown" in text and issue in text


@pytest.mark.parametrize(("run", "peers", "expected"), [
    ("run1", ["pick", "place"], ["pick", "place", "pick"]),
    ("run1", ["pick"], ["pick", "pick"]),
    ("run2", ["pick"], []),
])
def test_delivery(tmp_path: Path, run: str, peers: list[str], expected: list[str]) -> None:
    execution(tmp_path)
    assert BeforeAfterNode in NODE_TYPES
    ctx = Mock(spec=NodeContext, node_id="watch", instance_id="i1", run_id=run, session_dir=tmp_path)
    ctx.ref_dir.side_effect = lambda ref: tmp_path / ref.folder / ref.key
    ctx.wait_for_run_permission = AsyncMock(return_value=True)
    live = tuple(Peer(node=n, type="robot_agent", state="running") for n in peers)
    ctx.peers.side_effect = [live, live, ()]
    node = BeforeAfterNode(BeforeAfterNode.Params(body="demo"))
    assert asyncio.run(node.run(ctx)).name == "done"
    calls = ctx.send_message.await_args_list
    assert sorted(call.args[0] for call in calls) == sorted(expected)
    if calls:
        assert all(call.kwargs["text"].startswith("[0 -> 3]") for call in calls[:-1])
        assert calls[-1].kwargs["text"].startswith("[3 -> 4]")
    for call in calls:
        arm = {"pick": "left", "place": "right"}[call.args[0]]
        assert f"/ {arm} /" in call.kwargs["text"]
        ref, = call.kwargs["refs"]
        assert (ctx.ref_dir(ref) / "comparison.png").is_file()
    ctx.get_model_client.assert_not_called()


def test_runtime(tmp_path: Path) -> None:
    """Two node processes, real graph bus, image ref and robot agent's history boundary."""
    asyncio.run(_runtime(tmp_path / "workspace"))


async def _runtime(tmp_path: Path) -> None:
    init_workspace(tmp_path)
    session = tmp_path / "sessions" / "demo"
    config = load_config(tmp_path)
    registry = load_registry(config, session)
    registry.register_from_file(Path(__file__).with_name("scripted_actor.py"), "v1")
    storage = await SqliteStorage.open(session)
    await storage.create_session("demo")
    runtime = await RuntimeService.open(storage, config, registry)
    driver = make_driver()
    driver.execute_action.side_effect = [{"left": "closed"}]
    sim = _Simulation(driver, session, 0, 98, False, False)
    try:
        assert sim.writer.quiet.wait(5)
        driver.get_gripper.return_value = 0.42
        graph = Graph(nodes=(NodeSpec(id="pick", type="scripted_actor", code="v1"),
                             NodeSpec(id="watch", type="before_after", params={"body": "demo"})),
                      connections=(Connection(node="watch", peer="pick"),))
        run = await runtime.start_run(graph)
        async with asyncio.timeout(50):
            while True:
                await asyncio.sleep(0.05)
                if sim.writer.quiet.is_set() and not driver.execute_action.called:
                    sim._step()
                status = await runtime.status(run.run_id)
                if status.run.status == "idle":
                    break
        assert {n.node_id: n.outcome for n in status.nodes} == {"pick": "received", "watch": "done"}, status.nodes
    finally:
        sim.close()
        await runtime.aclose()
        await storage.aclose()


@pytest.mark.parametrize("follow", [True, False])
def test_x5(tmp_path: Path, follow: bool) -> None:
    """Project the shipped X5 mesh into synthetic RGB-D. Exercise the real finger mask without Isaac Sim."""
    from types import SimpleNamespace

    from emerge.nodes.grasp_preview.gripper import Gripper

    folder = Path(__file__).resolve().parents[1] / "third_party/RoboDojo/Assets/Robots/x5"
    if not (folder / "robot_config.yml").is_file():
        pytest.skip("optional RoboDojo X5 assets unavailable")
    yaml = pytest.importorskip("yaml")
    from robot.robodojo import RoboDojoDriver

    config = yaml.safe_load((folder / "robot_config.yml").read_text())
    config["urdf_path"] = folder / config["urdf_path"]
    config["ee_link_name"] = config["ee_link"]
    robodojo = Mock(spec=RoboDojoDriver)
    robodojo._robot.return_value = SimpleNamespace(**config)
    parts = RoboDojoDriver.gripper(robodojo, "left")
    assert len(parts) == 3
    driver = make_driver()
    driver.gripper.return_value = parts
    driver.execute_action.side_effect = [{"left": "moved"}]
    driver.get_gripper.return_value = 0.63
    k = driver.get_intrinsics.return_value
    mesh = Gripper([vars(part) for part in parts], 0.63)

    def render(x: int, block: int) -> list[float]:
        pose = [(x - 240) / 1000, 0.032, 0.6, 2**-0.5, 0, 0, 2**-0.5]
        driver.get_ee_pose.return_value = pose
        rgb, depth = scene(None)
        rgb[185:239, block - 22:block + 23] = [183, 59, 75]
        depth[185:239, block - 22:block + 23] = 0.60
        ids, distances, shades = mesh.raster(*depth.shape, k, pose_matrix(pose))
        visible = (ids >= 0) & (distances[ids] < depth)
        rgb[visible] = shades[ids[visible], None] * [70, 100, 132]
        depth[visible] = distances[ids[visible]]
        driver.get_images.return_value = {"cam_head": rgb}
        driver.get_depths.return_value = {"cam_head": depth}
        return pose

    render(150, 150)
    sim = _Simulation(driver, tmp_path, 0, 98, False, False)
    try:
        assert sim.writer.quiet.wait(5)
        client = RobotClient(tmp_path, "demo", "run1", "pick")
        goal = render(330, 330 if follow else 150)
        client.send_action({"left": {"action_type": "move_ee", "parameters": {"pose": goal}}})
        assert sim._step()
    finally:
        sim.close()
    text = compare(client, client.executions_since(-1)[1][0], "left", tmp_path / "x5.png")
    print(text)
    assert "18.00 cm" in text
    assert ("similar to hand" if follow else "nearly still") in text
