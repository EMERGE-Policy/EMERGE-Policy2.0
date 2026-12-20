"""Unit and end-to-end verification tests for the `before_after` comparison node.

Covers:
    1. Built-in node registration and graph validation with `robot_agent` connections.
    2. Exact end-effector displacement, rotation, and command target error (move_ee and ego_*).
    3. Gripper closing analysis (holding an object vs empty close).
    4. Fixed-camera RGB + depth object-change detection and side-by-side visualization.
    5. Wrist-camera handling (skips global static-frame diffing).
    6. End-to-end asynchronous tick watching, holder-aware message routing, ref image writing,
       and automatic `done` exit when connected peers end.
"""

from __future__ import annotations

import asyncio
import math
import os
import sys
import types
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

# `robot.base.protocol.fileio` uses POSIX `fcntl.flock` and `os.fchmod`; stub them only when running tests on Windows.
if sys.platform == "win32":
    if "fcntl" not in sys.modules:
        _fcntl = types.ModuleType("fcntl")
        _fcntl.LOCK_EX = 2  # type: ignore[attr-defined]
        _fcntl.LOCK_UN = 8  # type: ignore[attr-defined]
        _fcntl.flock = lambda fd, op: None  # type: ignore[attr-defined]
        sys.modules["fcntl"] = _fcntl
    if not hasattr(os, "fchmod"):
        os.fchmod = lambda fd, mode: None  # type: ignore[attr-defined]

import numpy as np
import pytest
from PIL import Image, ImageDraw

from robot.base.protocol.actions import Action, ActionFile, Arm, Holder, Status
from robot.base.protocol.fileio import write_json
from robot.base.protocol.paths import (
    action_path,
    body_dir,
    body_path,
    depth_path,
    image_path,
    observation_path,
    robot_dir,
    state_path,
)

from emerge.exceptions import NodeError
from emerge.graph.edge import Connection
from emerge.graph.graph import Graph, NodeSpec
from emerge.graph.messages import NodeMessage, Peer, Ref
from emerge.graph.registry import NodeLocator, NodeRegistry
from emerge.graph.validation import validate
from emerge.nodes import NODE_TYPES, BeforeAfterNode
from emerge.nodes.before_after import compare_ticks


def _intrinsics() -> list[list[float]]:
    return [[300.0, 0.0, 160.0], [0.0, 300.0, 120.0], [0.0, 0.0, 1.0]]


def _extrinsics() -> list[list[float]]:
    # Camera placed at z = 1.0 m looking straight down (-z in body frame -> +z in OpenCV camera frame).
    return [
        [1.0, 0.0, 0.0, 0.0],
        [0.0, -1.0, 0.0, 0.0],
        [0.0, 0.0, -1.0, 1.0],
        [0.0, 0.0, 0.0, 1.0],
    ]


def _render_synthetic_scene(
    width: int = 320,
    height: int = 240,
    *,
    obj_center: tuple[int, int] = (210, 130),
    obj_depth: float = 0.72,
    ee_center: tuple[int, int] = (100, 120),
) -> tuple[np.ndarray, np.ndarray]:
    """Synthetic tabletop RGB and depth images with a movable red block and a grey end effector."""
    img = Image.new("RGB", (width, height), (210, 205, 195))
    draw = ImageDraw.Draw(img)
    # Subtle tabletop grid
    for gx in range(0, width, 40):
        draw.line([(gx, 0), (gx, height)], fill=(195, 190, 180), width=1)
    for gy in range(0, height, 40):
        draw.line([(0, gy), (width, gy)], fill=(195, 190, 180), width=1)
    # Red block (target object)
    ox, oy = obj_center
    draw.rectangle((ox - 20, oy - 18, ox + 20, oy + 18), fill=(210, 45, 45), outline=(120, 20, 20), width=2)
    # End effector marker
    ex, ey = ee_center
    draw.rectangle((ex - 10, ey - 10, ex + 10, ey + 10), fill=(70, 85, 105), outline=(30, 35, 45), width=2)

    depth = np.full((height, width), 0.90, dtype=np.float32)
    y0, y1 = max(0, oy - 18), min(height, oy + 18)
    x0, x1 = max(0, ox - 20), min(width, ox + 20)
    depth[y0:y1, x0:x1] = obj_depth
    return np.asarray(img), depth


def _write_body(session_dir: Path, body: str = "left") -> Path:
    folder = body_dir(robot_dir(session_dir), body)
    folder.mkdir(parents=True, exist_ok=True)
    write_json(
        body_path(folder),
        {
            "base_pose": None,
            "arms": {"left_arm": "ARX X5 arm"},
            "cameras": {
                "cam_head": "fixed, above and behind the table",
                "cam_left_wrist": "on the wrist of left_arm, looking along the fingers",
            },
            "actions": {
                "move_ee": "Move end effector to pose",
                "set_gripper": "Set gripper opening",
                "ego_move_forward": "Move forward along gripper axis",
            },
            "grippers": {"left_arm": []},
        },
    )
    write_json(action_path(folder), {"left_arm": {"holder": None, "action": None}})
    return folder


def _write_snapshot(
    session_dir: Path,
    folder: Path,
    tick: int,
    *,
    ee_pose: list[float],
    gripper: float,
    obj_center: tuple[int, int] = (210, 130),
    obj_depth: float = 0.72,
    ee_px: tuple[int, int] = (100, 120),
) -> tuple[dict[str, Any], dict[str, Any]]:
    rgb, depth = _render_synthetic_scene(obj_center=obj_center, obj_depth=obj_depth, ee_center=ee_px)
    cams_obs: dict[str, Any] = {}
    for cam in ("cam_head", "cam_left_wrist"):
        img_file = image_path(folder, tick, cam)
        img_file.parent.mkdir(parents=True, exist_ok=True)
        Image.fromarray(rgb).save(img_file, format="JPEG", quality=95)
        dep_file = depth_path(folder, tick, cam)
        np.savez_compressed(dep_file, depth=depth)
        cams_obs[cam] = {
            "image": img_file.relative_to(session_dir).as_posix(),
            "depth": dep_file.relative_to(session_dir).as_posix(),
            "intrinsics": _intrinsics(),
            "extrinsics": _extrinsics(),
        }

    state = {
        "tick": tick,
        "arms": {
            "left_arm": {
                "joint_positions": [0.0] * 6,
                "ee_pose": ee_pose,
                "gripper": gripper,
            }
        },
    }
    obs = {"tick": tick, "cameras": cams_obs, "extra": {}}
    write_json(observation_path(folder, tick), obs)
    write_json(state_path(folder, tick), state)
    write_json(observation_path(folder), obs)
    write_json(state_path(folder), state)

    # Return absolute-path observation matching RobotClient.read_observation()
    abs_obs = {
        "tick": tick,
        "cameras": {
            cam: {
                **entry,
                "image": str(session_dir / entry["image"]),
                "depth": str(session_dir / entry["depth"]),
            }
            for cam, entry in cams_obs.items()
        },
        "extra": {},
    }
    return state, abs_obs


class _FakeContext:
    """Minimal in-process `NodeContext` double for testing `BeforeAfterNode.run`."""

    def __init__(self, session_dir: Path, peers: list[Peer], run_id: str = "R1") -> None:
        self.node_id = "diff_left"
        self.instance_id = "diff_left@v1"
        self.run_id = run_id
        self.session_dir = session_dir
        self.artifacts_dir = session_dir / "runs" / run_id / "nodes" / self.node_id / self.instance_id
        self.instance_description = "Compare left body actions"
        self.outcomes = BeforeAfterNode.outcomes
        self._peers = list(peers)
        self.sent: list[dict[str, Any]] = []
        self._seq = 0
        self._running = True
        self._wake = asyncio.Event()

    def set_peers(self, peers: list[Peer]) -> None:
        self._peers = list(peers)
        self._wake.set()

    def peers(self) -> tuple[Peer, ...]:
        return tuple(self._peers)

    def ref_dir(self, ref: Ref) -> Path:
        return (
            self.session_dir
            / "runs"
            / self.run_id
            / "nodes"
            / ref.producer
            / ref.producer_instance
            / ref.folder
            / ref.key
        )

    async def wait_for_run_permission(self) -> bool:
        return self._running

    async def wait_for_message(self, timeout: float) -> bool:
        self._wake.clear()
        try:
            await asyncio.wait_for(self._wake.wait(), timeout=timeout)
            return True
        except TimeoutError:
            return False

    async def send_message(
        self,
        to: str,
        *,
        text: str | None = None,
        data: Mapping[str, Any] | None = None,
        refs: Iterable[Ref] = (),
    ) -> NodeMessage:
        self._seq += 1
        ref_tuple = tuple(refs)
        msg = NodeMessage(
            sender=self.node_id,
            seq=self._seq,
            timestamp=0.0,
            content_time=self._seq,
            text=text or "",
            data=dict(data) if data is not None else None,
            refs=ref_tuple,
        )
        self.sent.append({"to": to, "message": msg})
        return msg


def test_builtin_registration_and_graph_validation() -> None:
    assert BeforeAfterNode in NODE_TYPES
    registry = NodeRegistry()
    for cls in NODE_TYPES:
        registry.register(cls, NodeLocator(origin="module", module=cls.__module__))
    entry = registry.find_entry("before_after")
    assert entry is not None and entry.cls is BeforeAfterNode

    graph = Graph(
        nodes=(
            NodeSpec(id="pick", type="robot_agent", params={"body": "left", "task": "pick the red block"}),
            NodeSpec(id="diff", type="before_after", params={"body": "left"}),
        ),
        connections=(Connection(node="pick", peer="diff"),),
    )
    result = validate(graph, registry)
    assert result.ok, result.issues


def test_move_ee_kinematics_and_target_error(tmp_path: Path) -> None:
    folder = _write_body(tmp_path)
    # 90-degree rotation around Z: [cos(pi/4), 0, 0, sin(pi/4)]
    q90 = [math.cos(math.pi / 4), 0.0, 0.0, math.sin(math.pi / 4)]
    s0, o0 = _write_snapshot(tmp_path, folder, 0, ee_pose=[0.0, 0.0, 0.20, 1.0, 0.0, 0.0, 0.0], gripper=0.95)
    s1, o1 = _write_snapshot(tmp_path, folder, 1, ee_pose=[0.06, -0.08, 0.20, *q90], gripper=0.95)

    af = ActionFile(
        arms={
            "left_arm": Arm(
                holder=Holder("R1", "pick"),
                action=Action(
                    id="a1",
                    run="R1",
                    action_type="move_ee",
                    parameters={"pose": [0.06, -0.08, 0.20, *q90]},
                    status=Status.COMPLETED,
                    result="Ran.",
                ),
            )
        }
    )
    comp = compare_ticks("left", s0, s1, o0, o1, af, "cam_head")
    arm = comp.arms[0]
    assert arm.translation_cm == pytest.approx(10.0, abs=1e-3)
    assert arm.rotation_deg == pytest.approx(90.0, abs=1e-2)
    assert arm.target_error_cm == pytest.approx(0.0, abs=1e-3)
    assert arm.target_error_deg == pytest.approx(0.0, abs=1e-2)
    assert arm.reached_target is True
    assert "within tolerance" in comp.text


def test_ego_action_command_error_and_off_target(tmp_path: Path) -> None:
    folder = _write_body(tmp_path)
    s0, o0 = _write_snapshot(tmp_path, folder, 0, ee_pose=[0.0, 0.0, 0.20, 1.0, 0.0, 0.0, 0.0], gripper=0.90)
    # Commanded 5 cm forward, actually moved 2 cm -> 3 cm error (off target)
    s1, o1 = _write_snapshot(tmp_path, folder, 1, ee_pose=[0.02, 0.0, 0.20, 1.0, 0.0, 0.0, 0.0], gripper=0.90)
    af = ActionFile(
        arms={
            "left_arm": Arm(
                action=Action(
                    id="a2",
                    run="R1",
                    action_type="ego_move_forward",
                    parameters={"cm": 5.0},
                    status=Status.COMPLETED,
                    result="Ran.",
                )
            )
        }
    )
    comp = compare_ticks("left", s0, s1, o0, o1, af, "cam_head")
    arm = comp.arms[0]
    assert arm.translation_cm == pytest.approx(2.0, abs=1e-3)
    assert arm.target_error_cm == pytest.approx(3.0, abs=1e-3)
    assert arm.reached_target is False
    assert "off target" in comp.text


def test_gripper_grasp_vs_empty_close(tmp_path: Path) -> None:
    folder = _write_body(tmp_path)
    s0, o0 = _write_snapshot(tmp_path, folder, 0, ee_pose=[0.0, 0.0, 0.20, 1.0, 0.0, 0.0, 0.0], gripper=0.98)
    s_hold, o_hold = _write_snapshot(tmp_path, folder, 1, ee_pose=[0.0, 0.0, 0.20, 1.0, 0.0, 0.0, 0.0], gripper=0.45)
    s_empty, o_empty = _write_snapshot(tmp_path, folder, 2, ee_pose=[0.0, 0.0, 0.20, 1.0, 0.0, 0.0, 0.0], gripper=0.19)

    close_action = ActionFile(
        arms={
            "left_arm": Arm(
                action=Action(
                    id="g1",
                    run="R1",
                    action_type="set_gripper",
                    parameters={"gripper": 0.0},
                    status=Status.COMPLETED,
                    result="Ran.",
                )
            )
        }
    )
    comp_hold = compare_ticks("left", s0, s_hold, o0, o_hold, close_action, "cam_head")
    assert "likely holding an object" in comp_hold.arms[0].gripper_note
    assert "est. gap 2.9 cm" in comp_hold.arms[0].gripper_note

    comp_empty = compare_ticks("left", s0, s_empty, o0, o_empty, close_action, "cam_head")
    assert "likely empty grasp" in comp_empty.arms[0].gripper_note


def test_scene_rgb_depth_diff_and_wrist_camera(tmp_path: Path) -> None:
    folder = _write_body(tmp_path)
    # Move red block from (210, 130) at depth 0.72 m to (245, 110) at depth 0.65 m (lifted by 7 cm)
    s0, o0 = _write_snapshot(
        tmp_path, folder, 0, ee_pose=[-0.15, 0.0, 0.25, 1.0, 0.0, 0.0, 0.0], gripper=0.95, obj_center=(210, 130), obj_depth=0.72
    )
    s1, o1 = _write_snapshot(
        tmp_path, folder, 1, ee_pose=[-0.05, 0.02, 0.25, 1.0, 0.0, 0.0, 0.0], gripper=0.42, obj_center=(245, 110), obj_depth=0.65
    )
    af = ActionFile(arms={"left_arm": Arm()})

    comp_fixed = compare_ticks("left", s0, s1, o0, o1, af, "cam_head", is_wrist_camera=False)
    assert comp_fixed.scene is not None
    assert comp_fixed.scene.bbox is not None
    assert comp_fixed.scene.changed_ratio > 0.01
    assert comp_fixed.scene.max_depth_change_cm is not None
    assert abs(comp_fixed.scene.max_depth_change_cm) >= 5.0
    assert comp_fixed.image is not None
    assert comp_fixed.image.width == 320 * 2 + 8

    comp_wrist = compare_ticks("left", s0, s1, o0, o1, af, "cam_left_wrist", is_wrist_camera=True)
    assert comp_wrist.scene is not None
    assert comp_wrist.scene.is_wrist_camera is True
    assert comp_wrist.scene.bbox is None
    assert "skipped" in comp_wrist.scene.note


@pytest.mark.asyncio
async def test_before_after_node_watches_ticks_routes_to_holder_and_exits(tmp_path: Path) -> None:
    folder = _write_body(tmp_path, "left")
    _write_snapshot(tmp_path, folder, 0, ee_pose=[-0.10, 0.0, 0.25, 1.0, 0.0, 0.0, 0.0], gripper=0.98)
    with ActionFile.edit(folder) as af:
        af.arm("left_arm").holder = Holder("R1", "op_left")

    peers = [
        Peer(node="op_left", type="robot_agent", description="operates left", state="running"),
        Peer(node="observer", type="verify", description="watches", state="running"),
    ]
    ctx = _FakeContext(tmp_path, peers)
    node = BeforeAfterNode(BeforeAfterNode.Params(body="left", poll_interval=0.02))
    task = asyncio.create_task(node.run(ctx))

    await asyncio.sleep(0.06)
    # Publish tick 1: move_ee to approach object
    with ActionFile.edit(folder) as af:
        af.arm("left_arm").action = Action(
            id="act1",
            run="R1",
            action_type="move_ee",
            parameters={"pose": [0.02, 0.0, 0.20, 1.0, 0.0, 0.0, 0.0]},
            status=Status.COMPLETED,
            result="Ran.",
        )
    _write_snapshot(
        tmp_path,
        folder,
        1,
        ee_pose=[0.02, 0.0, 0.20, 1.0, 0.0, 0.0, 0.0],
        gripper=0.98,
        obj_center=(210, 130),
        obj_depth=0.72,
    )
    await asyncio.sleep(0.08)

    # Publish tick 2: close gripper & lift object
    with ActionFile.edit(folder) as af:
        af.arm("left_arm").action = Action(
            id="act2",
            run="R1",
            action_type="set_gripper",
            parameters={"gripper": 0.0},
            status=Status.COMPLETED,
            result="Ran.",
        )
    _write_snapshot(
        tmp_path,
        folder,
        2,
        ee_pose=[0.02, 0.0, 0.28, 1.0, 0.0, 0.0, 0.0],
        gripper=0.44,
        obj_center=(230, 115),
        obj_depth=0.64,
    )
    await asyncio.sleep(0.08)

    # End all peers -> node should exit cleanly with Outcome("done")
    ctx.set_peers([
        Peer(node="op_left", type="robot_agent", description="operates left", state="ended", outcome="success"),
        Peer(node="observer", type="verify", description="watches", state="ended", outcome="true"),
    ])
    outcome = await asyncio.wait_for(task, timeout=2.0)

    assert outcome.name == "done"
    assert "compared 2 transition(s)" in outcome.reason
    assert len(ctx.sent) == 2
    assert all(item["to"] == "op_left" for item in ctx.sent)

    first_msg: NodeMessage = ctx.sent[0]["message"]
    second_msg: NodeMessage = ctx.sent[1]["message"]
    assert first_msg.data["before_tick"] == 0 and first_msg.data["after_tick"] == 1
    assert second_msg.data["before_tick"] == 1 and second_msg.data["after_tick"] == 2
    assert "likely holding an object" in second_msg.text
    for msg in (first_msg, second_msg):
        assert len(msg.refs) == 1
        img_file = ctx.ref_dir(msg.refs[0]) / "comparison.png"
        assert img_file.is_file()


@pytest.mark.asyncio
async def test_invalid_body_and_camera_raise_node_error(tmp_path: Path) -> None:
    _write_body(tmp_path, "left")
    ctx = _FakeContext(tmp_path, [])

    bad_body = BeforeAfterNode(BeforeAfterNode.Params(body="nonexistent"))
    with pytest.raises(NodeError, match="no body 'nonexistent'"):
        await bad_body.run(ctx)

    bad_cam = BeforeAfterNode(BeforeAfterNode.Params(body="left", camera="cam_missing"))
    with pytest.raises(NodeError, match="has no camera 'cam_missing'"):
        await bad_cam.run(ctx)
