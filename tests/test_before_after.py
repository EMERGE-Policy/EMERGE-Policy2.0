"""Exercise before/after measurements against known geometry and their delivery to a real agent process.

The scene is in body coordinates (metres). RGB and optical depth come from the same ray intersections;
the simulation and the two-tick tests use the same camera model, not the comparison's projection code.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import math
from collections.abc import Iterator
from dataclasses import dataclass, replace
from functools import partial
from http.server import BaseHTTPRequestHandler, HTTPServer
from multiprocessing.connection import Connection
from pathlib import Path
from threading import Event, Thread
from typing import Any
from unittest.mock import patch

import httpx
import numpy as np
import pytest
import trimesh
from PIL import Image
from pydantic import ValidationError

from emerge.application import Application, load_registry
from emerge.config import init_workspace, load_config
from emerge.exceptions import StopRequested
from emerge.graph.graph import Graph
from emerge.graph.messages import NodeMessage, Peer, Ref
from emerge.nodes import NODE_TYPES
from emerge.nodes.before_after import BeforeAfterNode
from emerge.nodes.before_after.compare import Comparison, _region, _View, compare_ticks
from emerge.runtime.process import node_process_main
from emerge.storage.artifacts import graph_file, node_dir
from emerge.tools_library.images import GAP
from robot import RobotClient
from robot.base.protocol.fileio import write_json
from robot.base.protocol.manifest import Body, Manifest
from robot.base.protocol.paths import observation_path, state_path
from robot.base.simulation.driver import ActionSpec, RobotDriver
from robot.base.simulation.loop import run_simulation
from robot.robodojo.driver import ACTIONS, ARM

_Point = tuple[float, float, float]
_WIDTH, _HEIGHT = 240, 160
_K = np.array([[240, 0, 119.5], [0, 240, 79.5], [0, 0, 1]])
_CUBE: _Point = (0.30, 0.02, 0.02)
_IDENTITY = (1.0, 0.0, 0.0, 0.0)


def _extrinsics(origin: _Point) -> np.ndarray:
    camera = np.diag([1., -1., -1., 1.])
    camera[:3, 3] = origin
    return camera


def _render(
    origin: _Point,
    cubes: tuple[_Point, ...],
    *,
    half: float = 0.02,
    boxes: tuple[tuple[_Point, _Point, tuple[int, int, int]], ...] = (),
) -> tuple[np.ndarray, np.ndarray]:
    """Nearest forward ray intersection with the table, axis-aligned cubes, and optional colored boxes."""
    rows, cols = np.indices((_HEIGHT, _WIDTH))
    rays = np.stack(((cols - _K[0, 2]) / _K[0, 0], (_K[1, 2] - rows) / _K[1, 1], -np.ones_like(rows)), axis=-1)
    depth = np.full(rows.shape, origin[2], dtype=np.float32)
    table = origin + depth[..., None] * rays
    checks = np.floor(table[..., :2] * 20).sum(axis=-1).astype(int) % 2
    rgb = np.uint8(np.array([90, 105, 115]) + 65 * checks[..., None])
    items = [(*[(center, (half, half, half), (225, 30, 35)) for center in cubes], *boxes)]
    for center, extents, color in items[0]:
        ext = np.asarray(extents, dtype=float)
        near = (np.subtract(center, origin) - ext) / rays
        far = (np.subtract(center, origin) + ext) / rays
        entry = np.minimum(near, far).max(axis=-1)
        hit = (entry > 0) & (entry <= np.maximum(near, far).min(axis=-1)) & (entry < depth)
        depth[hit] = entry[hit]
        rgb[hit] = color
    return rgb, depth


@dataclass(frozen=True, slots=True)
class _Tick:
    pose: tuple[float, ...] = (0., 0., 0.1, *_IDENTITY)
    joints: tuple[float, ...] = (0., 0.)
    gripper: float = 0.98
    cubes: tuple[_Point, ...] = ()
    origin: _Point = (0., 0., 1.)


def _compare(
    root: Path, before: _Tick, after: _Tick, kind: str | None = None, *, params: dict[str, Any] | None = None,
    status: str = "completed", words: str = ARM, depth: bool = True, holes: bool = False, target: _Point | None = None,
    camera: str = "cam_head",
) -> Comparison:
    folder = root / "robot/left"
    write_json(folder / "body.json", {"arms": {"left_arm": words}, "actions": {}, "grippers": {},
                                      "cameras": {camera: camera}})
    for tick, scene in enumerate((before, after)):
        path = state_path(folder, tick)
        write_json(path, {"tick": tick, "arms": {"left_arm": {"joint_positions": scene.joints,
                   "ee_pose": scene.pose, "gripper": scene.gripper}}})
        rgb, z = _render(scene.origin, scene.cubes)
        image = path.with_name(f"{camera}.png")
        Image.fromarray(rgb).save(image)
        archive = image.with_suffix(".npz")
        if depth:
            if holes:
                r, c = np.nonzero(rgb[..., 0] == 225)
                z[r[::17], c[::17]] = np.nan
            np.savez(archive, depth=z)
        entry = {"image": str(image.relative_to(root)), "depth": str(archive.relative_to(root)) if depth else None,
                 "intrinsics": _K.tolist(), "extrinsics": _extrinsics(scene.origin).tolist()}
        write_json(observation_path(folder, tick), {"tick": tick, "cameras": {camera: entry}, "extra": {}})
    actions = {"left_arm": {"action_type": kind, "parameters": params or {}, "status": status}} if kind else None
    return compare_ticks(RobotClient(root, "left"), 0, 1, actions=actions, target_point=target)


def test_move_ee_reached_and_ego_axes(tmp_path: Path) -> None:
    q = math.sqrt(0.5)
    before = _Tick(pose=(0.1, 0.1, 0.2, q, 0., 0., q))
    after = _Tick(pose=(0.08, 0.13, 0.26, 0., 0., 0., 1.))
    arm = _compare(tmp_path, before, after, "move_ee", params={"pose": after.pose}).arms[0]
    assert arm.ee_displacement_cm == pytest.approx(7)
    assert arm.ee_delta_body_cm == pytest.approx((-2, 3, 6))
    assert arm.ee_delta_ego_cm == pytest.approx((3, 2, 6))
    assert arm.ee_rotation_deg == pytest.approx(90)
    assert arm.target_pos_error_cm < 0.1 and arm.target_rot_error_deg < 0.1
    assert arm.target_reached is True


def test_move_ee_shortfall_and_failed_status(tmp_path: Path) -> None:
    before = _Tick()
    goal = (0.1, 0., 0.1, *_IDENTITY)
    after = _Tick(pose=(0.06, 0., 0.1, *_IDENTITY))
    arm = _compare(tmp_path, before, after, "move_ee", params={"pose": goal}).arms[0]
    assert arm.target_pos_error_cm == pytest.approx(4, abs=0.1)
    assert arm.target_reached is False
    failed = _compare(tmp_path, before, after, "move_ee", params={"pose": after.pose}, status="failed")
    assert failed.arms[0].target_reached is False and "(failed)" in failed.text


_Q = math.sqrt(0.5)


@pytest.mark.parametrize(("kind", "end"), [
    ("ego_move_forward", (0., 0.1, 0.1, _Q, 0., 0., _Q)),
    ("ego_move_backward", (0., -0.1, 0.1, _Q, 0., 0., _Q)),
    ("ego_move_left", (-0.1, 0., 0.1, _Q, 0., 0., _Q)),
    ("ego_move_right", (0.1, 0., 0.1, _Q, 0., 0., _Q)),
    ("ego_move_up", (0., 0., 0.2, _Q, 0., 0., _Q)),
    ("ego_move_down", (0., 0., 0.0, _Q, 0., 0., _Q)),
    ("ego_turn_left", (0., 0., 0.1, 0., 0., 0., 1.)),
    ("ego_turn_right", (0., 0., 0.1, 1., 0., 0., 0.)),
    ("ego_tilt_up", (0., 0., 0.1, 0.5, 0.5, -0.5, 0.5)),
    ("ego_tilt_down", (0., 0., 0.1, 0.5, -0.5, 0.5, 0.5)),
    ("ego_twist_left", (0., 0., 0.1, 0.5, -0.5, -0.5, 0.5)),
    ("ego_twist_right", (0., 0., 0.1, 0.5, 0.5, 0.5, 0.5)),
])
def test_ego_actions_targets(tmp_path: Path, kind: str, end: tuple[float, ...]) -> None:
    before = _Tick(pose=(0., 0., 0.1, _Q, 0., 0., _Q))
    params = {"cm": 10} if kind.startswith("ego_move") else {"degrees": 90}
    arm = _compare(tmp_path, before, _Tick(pose=end), kind, params=params).arms[0]
    assert arm.target_pos_error_cm < 0.1 and arm.target_rot_error_deg < 0.1
    assert arm.target_reached is True


@pytest.mark.parametrize(("kind", "angle", "error"), [("move_joints", 30, 0), ("move_joints", 18, 12),
                                                       ("go_home", 0, 0), ("go_home", -10, 10)])
def test_move_joints_and_go_home(tmp_path: Path, kind: str, angle: int, error: int) -> None:
    params = {"joints": [0., math.radians(30)]} if kind == "move_joints" else {}
    after = _Tick(joints=(0., math.radians(angle)))
    arm = _compare(tmp_path, _Tick(joints=(0., 0.4)), after, kind, params=params).arms[0]
    assert arm.target_joint_error_deg == pytest.approx(error)
    assert arm.target_reached is (error == 0)


@pytest.mark.parametrize(("words", "command", "start", "end", "indication"), [
    (ARM, 0., 0.98, 0.55, "contact"), (ARM, 0., 0.98, 0.19, "empty"),
    (ARM, None, 0.55, 0.19, "unknown"), (ARM, None, 0.55, 0.54, "unknown"),
    (ARM, 1., 0.55, 0.99, "opened"), ("generic", 0., 0.98, 0.089, "empty"),
    ("generic", 0., 0.98, 0.091, "contact"),
])
def test_gripper_grasp_indications(tmp_path: Path, words: str, command: float | None, start: float,
                                  end: float, indication: str) -> None:
    after = _Tick(gripper=end, pose=(0.06, 0., 0.1, *_IDENTITY))
    kind, params = ("move_ee", {"pose": after.pose}) if command is None else ("set_gripper", {"gripper": command})
    result = _compare(tmp_path, _Tick(gripper=start), after, kind, params=params, words=words)
    assert result.arms[0].grasp_indication == indication
    if end == 0.55:
        assert result.arms[0].estimated_width_cm == pytest.approx(3.94, abs=0.05)
        assert "(contact, ~3.9cm)" in result.text
    if words != ARM:
        assert result.arms[0].estimated_width_cm is None and "~" not in result.text


_BEFORE = _Tick(cubes=((0., 0., 0.02),))
_AFTER = _Tick(cubes=((0.08, -0.05, 0.08),))


def test_fixed_camera_3d_object_displacement_and_nan_safety(tmp_path: Path) -> None:
    result = _compare(tmp_path, _BEFORE, _AFTER, holes=True)
    change = result.object_change
    assert change.camera_moved is False and change.moved is True
    assert change.bbox_before is not None and change.bbox_after is not None
    assert change.displacement_cm == pytest.approx(math.sqrt(125), abs=1.5)
    assert change.delta_body_cm == pytest.approx((8, -5, 6), abs=1)
    json.dumps(result.data, allow_nan=False)
    assert "nan" not in result.text.lower()


def test_region_preserves_rgb_bounds_with_invalid_depth() -> None:
    z = np.array([[np.inf, -1., 0., np.nan, 2.]], dtype=np.float32)
    view = _View(np.zeros((1, 5, 3), dtype=np.uint8), z, np.eye(3), np.eye(4))
    mask = np.ones(z.shape, dtype=bool)
    box, center, point = _region(view, mask)
    assert (box, center) == ((0, 0, 4, 0), (2., 0.))
    assert point == pytest.approx((8., 0., 2.))
    mask[0, -1] = False
    assert _region(view, mask) == ((0, 0, 3, 0), (1.5, 0.), None)


def test_fixed_camera_rgb_only_without_depth(tmp_path: Path) -> None:
    change = _compare(tmp_path, _Tick(), _AFTER, depth=False).object_change
    assert change.moved is True and change.bbox_after is not None
    assert change.displacement_cm is None


def test_moving_camera_ego_motion_compensation(tmp_path: Path) -> None:
    origin = (0.04, 0., 1.)
    static = _compare(tmp_path, _BEFORE, replace(_BEFORE, origin=origin), camera="cam_left_wrist").object_change
    assert static.camera_moved is True and static.changed_ratio < 0.01 and static.moved is False
    changed = _compare(tmp_path, _BEFORE, replace(_AFTER, origin=origin), camera="cam_left_wrist").object_change
    assert changed.camera_moved is True and changed.moved is True


def test_moving_camera_without_depth(tmp_path: Path) -> None:
    result = _compare(tmp_path, _BEFORE, replace(_AFTER, origin=(0.04, 0., 1.)), depth=False)
    assert result.object_change.camera_moved is True and result.object_change.moved is False
    assert "camera moved without depth; scene change not evaluated" in result.text


def test_target_point_roi_filtering(tmp_path: Path) -> None:
    before = _Tick(cubes=((-0.32, 0., 0.02), (0.24, 0., 0.02)))
    after = _Tick(cubes=((-0.24, 0., 0.02), (0.32, 0., 0.02)))
    for index in (0, 1):
        change = _compare(tmp_path, before, after, target=before.cubes[index]).object_change
        for box in (change.bbox_before, change.bbox_after):
            assert box is not None
            assert box[2] < _WIDTH / 2 if index == 0 else box[0] > _WIDTH / 2


def test_comparison_image_rendered_cleanly(tmp_path: Path) -> None:
    image = _compare(tmp_path, _BEFORE, _AFTER).image
    assert image.mode == "RGB" and image.width >= 2 * _WIDTH + GAP and image.height > _HEIGHT
    encoded = io.BytesIO()
    image.save(encoded, format="PNG")
    with Image.open(encoded) as decoded:
        assert decoded.format == "PNG"
        np.testing.assert_array_equal(decoded, image)


@pytest.mark.parametrize(("open_gripper", "expected_target", "expected_indication"), [
    ({}, 1.0, "opened"),
    ({"open_gripper": False}, None, "unchanged"),
])
def test_go_home_open_gripper_target(
    tmp_path: Path, open_gripper: dict[str, Any], expected_target: float | None, expected_indication: str,
) -> None:
    end_g = 0.98 if expected_target is not None else 0.55
    arm = _compare(tmp_path, _Tick(gripper=0.55), _Tick(gripper=end_g), "go_home", params=open_gripper).arms[0]
    assert arm.target_gripper == expected_target
    assert arm.grasp_indication == expected_indication


@pytest.mark.parametrize("shift_cm", [1.0, 1.5])
def test_partial_overlap_small_object_displacement(tmp_path: Path, shift_cm: float) -> None:
    """Small shifts (< object width) reconstruct full before/after silhouettes instead of returning object width."""
    folder = tmp_path / "robot/left"
    write_json(folder / "body.json", {"arms": {"left_arm": ARM}, "actions": {}, "grippers": {},
                                      "cameras": {"cam_head": "fixed above table"}})
    stationary = (-0.20, -0.08, 0.03)
    for tick, center in enumerate(((0.02, 0.02, 0.03), (0.02 + shift_cm / 100, 0.02, 0.03))):
        path = state_path(folder, tick)
        write_json(path, {"tick": tick, "arms": {"left_arm": {"joint_positions": [0., 0.],
                   "ee_pose": [0., 0., 0.1, *_IDENTITY], "gripper": 0.98}}})
        rgb, z = _render((0., 0., 0.95), (center, stationary), half=0.03)
        image = path.with_name("cam_head.png")
        Image.fromarray(rgb).save(image)
        archive = image.with_suffix(".npz")
        np.savez(archive, depth=z)
        entry = {"image": str(image.relative_to(tmp_path)), "depth": str(archive.relative_to(tmp_path)),
                 "intrinsics": _K.tolist(), "extrinsics": _extrinsics((0., 0., 0.95)).tolist()}
        write_json(observation_path(folder, tick), {"tick": tick, "cameras": {"cam_head": entry}, "extra": {}})
    change = compare_ticks(RobotClient(tmp_path, "left"), 0, 1).object_change
    assert change.moved is True
    assert change.displacement_cm == pytest.approx(shift_cm, abs=0.35)
    assert change.delta_body_cm is not None and change.delta_body_cm[0] == pytest.approx(shift_cm, abs=0.35)


def test_own_gripper_mesh_self_masking(tmp_path: Path) -> None:
    """A moving gripper described in body.json['grippers'] does not trigger false object displacement."""
    mesh_file = tmp_path / "robot/left/gripper/left_arm/palm.stl"
    mesh_file.parent.mkdir(parents=True, exist_ok=True)
    trimesh.creation.box(extents=(0.06, 0.06, 0.04)).export(mesh_file)
    grippers = {"left_arm": [{"mesh": str(mesh_file.relative_to(tmp_path)),
                              "pose": [0., 0., 0., *_IDENTITY], "opening": [0., 0., 0.]}]}
    folder = tmp_path / "robot/left"
    write_json(folder / "body.json", {"arms": {"left_arm": ARM}, "actions": {}, "grippers": grippers,
                                      "cameras": {"cam_head": "fixed above table"}})
    stationary_cube = (-0.18, -0.05, 0.025)
    ee_poses = ((0.0, 0.0, 0.12, *_IDENTITY), (0.12, 0.02, 0.12, *_IDENTITY), (0.12, 0.02, 0.12, *_IDENTITY))
    cubes = (stationary_cube, stationary_cube, (-0.08, -0.05, 0.025))
    for tick, (pose, cube) in enumerate(zip(ee_poses, cubes, strict=True)):
        path = state_path(folder, tick)
        write_json(path, {"tick": tick, "arms": {"left_arm": {"joint_positions": [0., 0.],
                   "ee_pose": list(pose), "gripper": 0.98}}})
        hand_box = ((pose[0], pose[1], pose[2]), (0.03, 0.03, 0.02), (45, 55, 65))
        rgb, z = _render((0., 0., 0.95), (cube,), half=0.025, boxes=(hand_box,))
        image = path.with_name("cam_head.png")
        Image.fromarray(rgb).save(image)
        archive = image.with_suffix(".npz")
        np.savez(archive, depth=z)
        entry = {"image": str(image.relative_to(tmp_path)), "depth": str(archive.relative_to(tmp_path)),
                 "intrinsics": _K.tolist(), "extrinsics": _extrinsics((0., 0., 0.95)).tolist()}
        write_json(observation_path(folder, tick), {"tick": tick, "cameras": {"cam_head": entry}, "extra": {}})
    robot = RobotClient(tmp_path, "left")
    # Tick 0 -> 1: only the gripper moves 12 cm; masking suppresses false object change.
    arm_only = compare_ticks(robot, 0, 1).object_change
    assert arm_only.changed_ratio < 0.01 and arm_only.moved is False
    # Tick 0 -> 2: both gripper and cube move; cube's 10 cm displacement is still recovered cleanly.
    with_object = compare_ticks(robot, 0, 2).object_change
    assert with_object.moved is True
    assert with_object.displacement_cm == pytest.approx(10.0, abs=1.0)


@pytest.mark.asyncio
async def test_multi_peer_routing_and_distinct_focus(tmp_path: Path) -> None:
    """Automatic comparisons route to arm holders, share one ref when settings match, and split when they differ."""
    folder = tmp_path / "robot/left"
    write_json(folder / "body.json", {"arms": {"left_arm": ARM}, "actions": {}, "grippers": {},
                                      "cameras": {"cam_head": "fixed above table",
                                                  "cam_left_wrist": "on the wrist of left_arm"}})

    def publish(tick: int, cube: _Point, holder: str | None = None) -> None:
        state = {"tick": tick, "arms": {"left_arm": {"joint_positions": [0., 0.],
                 "ee_pose": [0.02 * tick, 0., 0.1, *_IDENTITY], "gripper": 0.98}}}
        write_json(state_path(folder, tick), state)
        write_json(state_path(folder), state)
        cams = {}
        for cam, origin in (("cam_head", (0., 0., 0.95)), ("cam_left_wrist", (0.02 * tick, 0., 0.45))):
            rgb, z = _render(origin, (cube,))
            img = state_path(folder, tick).with_name(f"{cam}.png")
            Image.fromarray(rgb).save(img)
            dep = state_path(folder, tick).with_name(f"{cam}_depth.npz")
            np.savez(dep, depth=z)
            cams[cam] = {"image": str(img.relative_to(tmp_path)), "depth": str(dep.relative_to(tmp_path)),
                         "intrinsics": _K.tolist(), "extrinsics": _extrinsics(origin).tolist()}
        obs = {"tick": tick, "cameras": cams, "extra": {}}
        write_json(observation_path(folder, tick), obs)
        write_json(observation_path(folder), obs)
        write_json(folder / "action.json", {
            "left_arm": {"holder": {"run": "r1", "node": holder} if holder else None, "action": None}
        })

    class _StubContext:
        node_id = "diff"
        instance_id = "diff@v1"
        run_id = "r1"
        session_dir = tmp_path

        def __init__(self) -> None:
            self._peers = (Peer(node="a", type="robot_agent", state="running"),
                           Peer(node="b", type="robot_agent", state="running"))
            self.inbox: list[NodeMessage] = []
            self.sent: list[tuple[str, str, dict[str, Any] | None, tuple[Ref, ...]]] = []
            self.stop = False
            self._step = 0

        def peers(self) -> tuple[Peer, ...]:
            return self._peers

        async def wait_for_run_permission(self) -> bool:
            return not self.stop

        async def take_messages(self) -> tuple[NodeMessage, ...]:
            out = tuple(self.inbox)
            self.inbox.clear()
            return out

        async def wait_for_message(self, timeout: float) -> bool:
            self._step += 1
            if self._step == 1:
                # Tick 1: nobody holds the arm, both peers share default settings -> one shared ref "0_1".
                publish(1, (0.06, 0., 0.02))
            elif self._step == 2:
                # Peer b switches to wrist camera; tick 2 -> distinct refs "1_2_a" and "1_2_b".
                self.inbox.append(NodeMessage(sender="b", seq=1, timestamp=1.0, content_time=1,
                                              data={"camera": "cam_left_wrist"}))
                publish(2, (0.10, 0., 0.02))
            elif self._step == 3:
                # Peer a holds left_arm at tick 3 -> routed only to a with single ref "2_3".
                publish(3, (0.14, 0., 0.02), holder="a")
            else:
                self._peers = (Peer(node="a", type="robot_agent", state="ended", outcome="success"),
                               Peer(node="b", type="robot_agent", state="ended", outcome="success"))
            return True

        def ref_dir(self, ref: Ref) -> Path:
            return tmp_path / "refs" / ref.folder / ref.key

        async def send_message(self, to: str, *, text: str | None = None,
                               data: dict[str, Any] | None = None, refs: list[Ref] = ()) -> NodeMessage:
            self.sent.append((to, text or "", data, tuple(refs)))
            return NodeMessage(sender=self.node_id, seq=len(self.sent), timestamp=1.0, content_time=len(self.sent))

    publish(0, (0., 0., 0.02))
    ctx = _StubContext()
    node = BeforeAfterNode(BeforeAfterNode.Params(body="left"))
    outcome = await node.run(ctx)  # type: ignore[arg-type]  # lightweight NodeContext stub for unit test
    assert outcome.name == "done"
    by_pair = [(to, refs[0].key) for to, _, _, refs in ctx.sent if refs]
    assert ("a", "0_1") in by_pair and ("b", "0_1") in by_pair
    assert ("a", "1_2_a") in by_pair and ("b", "1_2_b") in by_pair
    assert ("a", "2_3") in by_pair and not any(to == "b" and key.startswith("2_3") for to, key in by_pair)

    # Also verify StopRequested propagates cleanly when permission returns False.
    ctx.stop = True
    with pytest.raises(StopRequested):
        await node.run(ctx)  # type: ignore[arg-type]  # lightweight NodeContext stub for unit test


def test_dual_arm_simultaneous_motion_and_masking(tmp_path: Path) -> None:
    """Two arms moving at once are both measured, masked independently, and rendered without error."""
    grippers: dict[str, list[dict[str, Any]]] = {}
    for arm in ("left_arm", "right_arm"):
        mesh_file = tmp_path / f"robot/dual/gripper/{arm}/palm.stl"
        mesh_file.parent.mkdir(parents=True, exist_ok=True)
        trimesh.creation.box(extents=(0.05, 0.05, 0.04)).export(mesh_file)
        grippers[arm] = [{"mesh": str(mesh_file.relative_to(tmp_path)),
                          "pose": [0., 0., 0., *_IDENTITY], "opening": [0., 0., 0.]}]
    folder = tmp_path / "robot/dual"
    write_json(folder / "body.json", {
        "arms": {"left_arm": ARM, "right_arm": ARM}, "actions": {}, "grippers": grippers,
        "cameras": {"cam_head": "fixed above table"},
    })
    frames = [
        ((-0.12, 0.02, 0.12, *_IDENTITY), (0.12, -0.02, 0.12, *_IDENTITY), 0.98, 0.98, (0.0, 0.0, 0.025)),
        ((-0.02, 0.02, 0.12, *_IDENTITY), (0.06, -0.02, 0.12, *_IDENTITY), 0.55, 0.98, (0.0, 0.0, 0.025)),
    ]
    for tick, (lp, rp, lg, rg, cube) in enumerate(frames):
        path = state_path(folder, tick)
        write_json(path, {"tick": tick, "arms": {
            "left_arm": {"joint_positions": [0., 0.], "ee_pose": list(lp), "gripper": lg},
            "right_arm": {"joint_positions": [0., 0.], "ee_pose": list(rp), "gripper": rg},
        }})
        boxes = (
            ((lp[0], lp[1], lp[2]), (0.025, 0.025, 0.02), (55, 65, 75)),
            ((rp[0], rp[1], rp[2]), (0.025, 0.025, 0.02), (75, 65, 55)),
        )
        rgb, z = _render((0., 0., 0.95), (cube,), half=0.025, boxes=boxes)
        img, dep = path.with_name("cam_head.png"), path.with_name("cam_head_depth.npz")
        Image.fromarray(rgb).save(img)
        np.savez(dep, depth=z)
        write_json(observation_path(folder, tick), {"tick": tick, "cameras": {"cam_head": {
            "image": str(img.relative_to(tmp_path)), "depth": str(dep.relative_to(tmp_path)),
            "intrinsics": _K.tolist(), "extrinsics": _extrinsics((0., 0., 0.95)).tolist(),
        }}, "extra": {}})
    actions = {
        "left_arm": {"action_type": "move_ee", "parameters": {"pose": list(frames[1][0]), "gripper": 0.0},
                     "status": "completed"},
        "right_arm": {"action_type": "move_ee", "parameters": {"pose": list(frames[1][1])}, "status": "completed"},
    }
    comp = compare_ticks(RobotClient(tmp_path, "dual"), 0, 1, actions=actions)
    assert len(comp.arms) == 2
    by_name = {a.arm: a for a in comp.arms}
    assert by_name["left_arm"].ee_displacement_cm == pytest.approx(10.0, abs=0.1)
    assert by_name["left_arm"].grasp_indication == "contact"
    assert by_name["right_arm"].ee_displacement_cm == pytest.approx(6.0, abs=0.1)
    assert by_name["right_arm"].target_reached is True
    # Both moving grippers are masked out so the stationary cube triggers zero false motion.
    assert comp.object_change.changed_ratio < 0.01 and comp.object_change.moved is False
    assert comp.image.mode == "RGB"


def test_realistic_sensor_noise_robustness(tmp_path: Path) -> None:
    """Realistic RGB exposure jitter and 3 mm Gaussian depth noise cause no false static motion."""
    rng = np.random.default_rng(42)
    folder = tmp_path / "robot/left"
    write_json(folder / "body.json", {"arms": {"left_arm": ARM}, "actions": {}, "grippers": {},
                                      "cameras": {"cam_head": "fixed above table"}})
    scenes = ((0.0, 0.0, 0.03), (0.0, 0.0, 0.03), (0.09, -0.04, 0.03))
    for tick, center in enumerate(scenes):
        path = state_path(folder, tick)
        write_json(path, {"tick": tick, "arms": {"left_arm": {
            "joint_positions": [0., 0.], "ee_pose": [0., 0., 0.1, *_IDENTITY], "gripper": 0.98
        }}})
        rgb, z = _render((0., 0., 0.95), (center,), half=0.03)
        noisy_rgb = np.clip(rgb.astype(np.int16) + rng.integers(-5, 6, size=rgb.shape), 0, 255).astype(np.uint8)
        noisy_z = (z + rng.normal(0.0, 0.003, size=z.shape)).astype(np.float32)
        img, dep = path.with_name("cam_head.jpg"), path.with_name("cam_head_depth.npz")
        Image.fromarray(noisy_rgb).save(img, quality=92)
        np.savez(dep, depth=noisy_z)
        write_json(observation_path(folder, tick), {"tick": tick, "cameras": {"cam_head": {
            "image": str(img.relative_to(tmp_path)), "depth": str(dep.relative_to(tmp_path)),
            "intrinsics": _K.tolist(), "extrinsics": _extrinsics((0., 0., 0.95)).tolist(),
        }}, "extra": {}})
    robot = RobotClient(tmp_path, "left")
    static = compare_ticks(robot, 0, 1).object_change
    assert static.moved is False and static.changed_ratio < 0.002
    moved = compare_ticks(robot, 0, 2).object_change
    assert moved.moved is True
    assert moved.displacement_cm == pytest.approx(math.hypot(9.0, 4.0), abs=0.8)


def test_diagonal_partial_overlap_excludes_close_distractor(tmp_path: Path) -> None:
    """Diagonal small shift recovers exact 2D/3D vector while ignoring a nearby stationary cube."""
    folder = tmp_path / "robot/left"
    write_json(folder / "body.json", {"arms": {"left_arm": ARM}, "actions": {}, "grippers": {},
                                      "cameras": {"cam_head": "fixed above table"}})
    distractor = (-0.09, 0.02, 0.03)  # Only 3 cm gap from the moving 6 cm cube.
    for tick, center in enumerate(((0.0, 0.02, 0.03), (0.015, 0.005, 0.03))):
        path = state_path(folder, tick)
        write_json(path, {"tick": tick, "arms": {"left_arm": {
            "joint_positions": [0., 0.], "ee_pose": [0., 0., 0.1, *_IDENTITY], "gripper": 0.98
        }}})
        rgb, z = _render((0., 0., 0.95), (center, distractor), half=0.03)
        img, dep = path.with_name("cam_head.png"), path.with_name("cam_head_depth.npz")
        Image.fromarray(rgb).save(img)
        np.savez(dep, depth=z)
        write_json(observation_path(folder, tick), {"tick": tick, "cameras": {"cam_head": {
            "image": str(img.relative_to(tmp_path)), "depth": str(dep.relative_to(tmp_path)),
            "intrinsics": _K.tolist(), "extrinsics": _extrinsics((0., 0., 0.95)).tolist(),
        }}, "extra": {}})
    change = compare_ticks(RobotClient(tmp_path, "left"), 0, 1).object_change
    assert change.moved is True
    assert change.displacement_cm == pytest.approx(math.hypot(1.5, 1.5), abs=0.45)
    assert change.delta_body_cm == pytest.approx((1.5, -1.5, 0.0), abs=0.45)


def test_moving_camera_with_own_gripper_masking(tmp_path: Path) -> None:
    """Moving camera warp excludes own-gripper pixels before reprojection so neither hand nor ego-motion misleads."""
    mesh_file = tmp_path / "robot/left/gripper/left_arm/palm.stl"
    mesh_file.parent.mkdir(parents=True, exist_ok=True)
    trimesh.creation.box(extents=(0.05, 0.05, 0.03)).export(mesh_file)
    grippers = {"left_arm": [{"mesh": str(mesh_file.relative_to(tmp_path)),
                              "pose": [0., 0., 0., *_IDENTITY], "opening": [0., 0., 0.]}]}
    folder = tmp_path / "robot/left"
    write_json(folder / "body.json", {"arms": {"left_arm": ARM}, "actions": {}, "grippers": grippers,
                                      "cameras": {"cam_left_wrist": "on the wrist of left_arm"}})
    for tick, (pose, cam_origin, cube) in enumerate((
        ((0.0, 0.0, 0.14, *_IDENTITY), (0.0, 0.0, 0.95), (-0.12, 0.0, 0.025)),
        ((0.05, 0.0, 0.14, *_IDENTITY), (0.05, 0.0, 0.95), (-0.12, 0.0, 0.025)),
    )):
        path = state_path(folder, tick)
        write_json(path, {"tick": tick, "arms": {"left_arm": {
            "joint_positions": [0., 0.], "ee_pose": list(pose), "gripper": 0.98
        }}})
        hand_box = ((pose[0], pose[1], pose[2]), (0.025, 0.025, 0.015), (60, 70, 80))
        rgb, z = _render(cam_origin, (cube,), half=0.025, boxes=(hand_box,))
        img, dep = path.with_name("cam_left_wrist.png"), path.with_name("cam_left_wrist_depth.npz")
        Image.fromarray(rgb).save(img)
        np.savez(dep, depth=z)
        write_json(observation_path(folder, tick), {"tick": tick, "cameras": {"cam_left_wrist": {
            "image": str(img.relative_to(tmp_path)), "depth": str(dep.relative_to(tmp_path)),
            "intrinsics": _K.tolist(), "extrinsics": _extrinsics(cam_origin).tolist(),
        }}, "extra": {}})
    change = compare_ticks(RobotClient(tmp_path, "left"), 0, 1).object_change
    assert change.camera_moved is True and change.changed_ratio < 0.01 and change.moved is False


@pytest.mark.asyncio
async def test_node_error_resilience_late_body_and_baseline_preservation(tmp_path: Path) -> None:
    """Late-starting body.json, invalid requests, and explicit image pairs preserve baseline and never crash."""
    folder = tmp_path / "robot/left"

    def write_body_and_tick(tick: int, cube: _Point, action_id: str | None = None) -> None:
        if not (folder / "body.json").is_file():
            cams_desc = {"cam_head": "fixed", "cam_left_wrist": "on the wrist of left_arm"}
            write_json(folder / "body.json", {"arms": {"left_arm": ARM}, "actions": {}, "grippers": {},
                                              "cameras": cams_desc})
        state = {"tick": tick, "arms": {"left_arm": {"joint_positions": [0., 0.],
                 "ee_pose": [0.02 * tick, 0., 0.1, *_IDENTITY], "gripper": 0.98}}}
        write_json(state_path(folder, tick), state)
        write_json(state_path(folder), state)
        cams = {}
        for cam in ("cam_head", "cam_left_wrist"):
            rgb, z = _render((0., 0., 0.95), (cube,))
            img = state_path(folder, tick).with_name(f"{cam}.png")
            Image.fromarray(rgb).save(img)
            dep = state_path(folder, tick).with_name(f"{cam}_depth.npz")
            np.savez(dep, depth=z)
            cams[cam] = {"image": str(img.relative_to(tmp_path)), "depth": str(dep.relative_to(tmp_path)),
                         "intrinsics": _K.tolist(), "extrinsics": _extrinsics((0., 0., 0.95)).tolist()}
        obs = {"tick": tick, "cameras": cams, "extra": {}}
        write_json(observation_path(folder, tick), obs)
        write_json(observation_path(folder), obs)
        act = None if action_id is None else {
            "id": action_id, "run": "r1", "action_type": "move_ee",
            "parameters": {"pose": [0.02 * tick, 0., 0.1, *_IDENTITY]}, "status": "completed", "result": "Completed.",
        }
        write_json(folder / "action.json", {"left_arm": {"holder": None, "action": act}})

    class _LateContext:
        node_id = "diff"
        instance_id = "diff@v1"
        run_id = "r1"
        session_dir = tmp_path

        def __init__(self) -> None:
            self._peers = (Peer(node="worker", type="robot_agent", state="running"),)
            self.inbox: list[NodeMessage] = [
                # Request arriving before body.json exists must reply gracefully.
                NodeMessage(sender="worker", seq=1, timestamp=1.0, content_time=1,
                            data={"before_image": "robot/left/obs/0/cam_head.png",
                                  "after_image": "robot/left/obs/1/cam_head.png"}),
            ]
            self.sent: list[tuple[str, str, dict[str, Any] | None, tuple[Ref, ...]]] = []
            self._step = 0

        def peers(self) -> tuple[Peer, ...]:
            return self._peers

        async def wait_for_run_permission(self) -> bool:
            return True

        async def take_messages(self) -> tuple[NodeMessage, ...]:
            out = tuple(self.inbox)
            self.inbox.clear()
            return out

        async def wait_for_message(self, timeout: float) -> bool:
            self._step += 1
            if self._step == 1:
                write_body_and_tick(0, (0.0, 0.0, 0.02))
            elif self._step == 2:
                write_body_and_tick(1, (0.06, 0.0, 0.02), action_id="act_1")
            elif self._step == 3:
                # Cross-camera explicit request (must fail gracefully) + valid explicit request (must keep baseline=1).
                self.inbox.extend([
                    NodeMessage(sender="worker", seq=2, timestamp=1.0, content_time=2,
                                data={"before_image": "robot/left/obs/0/cam_head.png",
                                      "after_image": "robot/left/obs/1/cam_left_wrist.png"}),
                    NodeMessage(sender="worker", seq=3, timestamp=1.0, content_time=3,
                                data={"before_image": "robot/left/obs/0/cam_head.png",
                                      "after_image": "robot/left/obs/1/cam_head.png"}),
                ])
            elif self._step == 4:
                # Next tick with SAME stale action_id "act_1": must compare 1 -> 2 and NOT re-attribute act_1!
                write_body_and_tick(2, (0.12, 0.0, 0.02), action_id="act_1")
            elif self._step == 5:
                # Two publications between polls. The last action cannot explain the aggregate motion.
                write_body_and_tick(3, (0.13, 0.0, 0.02), action_id="act_2")
                write_body_and_tick(4, (0.14, 0.0, 0.02), action_id="act_3")
            else:
                self._peers = (Peer(node="worker", type="robot_agent", state="ended", outcome="success"),)
            return True

        def ref_dir(self, ref: Ref) -> Path:
            return tmp_path / "refs" / ref.folder / ref.key

        async def send_message(self, to: str, *, text: str | None = None,
                               data: dict[str, Any] | None = None, refs: list[Ref] = ()) -> NodeMessage:
            self.sent.append((to, text or "", data, tuple(refs)))
            return NodeMessage(sender=self.node_id, seq=len(self.sent), timestamp=1.0, content_time=len(self.sent))

    ctx = _LateContext()
    outcome = await BeforeAfterNode(BeforeAfterNode.Params(body="left")).run(ctx)  # type: ignore[arg-type]  # test stub
    assert outcome.name == "done"
    texts = [text for _, text, _, _ in ctx.sent]
    assert any("No snapshot yet" in t for t in texts)
    assert any("same camera" in t for t in texts)
    by_key = {refs[0].key: data for _, _, data, refs in ctx.sent if refs}
    assert {"0_1", "req_3", "1_2"} <= set(by_key)
    # Action act_1 was reported on 0 -> 1 and deduplicated on 1 -> 2.
    assert by_key["0_1"]["arms"][0]["action_type"] == "move_ee"
    assert by_key["1_2"]["arms"][0]["action_type"] is None
    assert by_key["2_4"]["action_paired"] is False
    assert by_key["2_4"]["arms"][0]["action_type"] is None
    assert by_key["2_4"]["arms"][0]["ee_displacement_cm"] == pytest.approx(4)
    assert by_key["2_4"]["arms"][0]["target_reached"] is None


def test_registration_and_schema_validation(tmp_path: Path) -> None:
    from web.hub import _builtin_catalog

    workspace = tmp_path / "workspace"
    init_workspace(workspace)
    assert BeforeAfterNode in NODE_TYPES
    assert load_registry(load_config(workspace), tmp_path).require_entry("before_after").cls is BeforeAfterNode
    # Web frontend recognizes before_after as a helper node automatically via its request_schema.
    web_entries = {entry["name"]: entry for entry in _builtin_catalog()}
    assert "before_after" in web_entries and web_entries["before_after"]["request_schema"] is not None
    with pytest.raises(ValidationError, match="give before_image and after_image together"):
        BeforeAfterNode.Request(before_image="before.png")
    for model, valid in ((BeforeAfterNode.Request, {}), (BeforeAfterNode.Params, {"body": "left"})):
        with pytest.raises(ValidationError, match="extra_forbidden"):
            model.model_validate({**valid, "unexpected": True})


class FakeRobotDriver(RobotDriver):
    """The wrist follows the EE; the cube follows only after the fingers close on it."""

    def __init__(self) -> None:
        self.pose = [0., 0., 0.15, *_IDENTITY]
        self.cube = _CUBE
        self.grasped = False
        self.opening = 0.98
        self.steps = 0
        self.stop = Event()
        self.views: dict[str, tuple[np.ndarray, np.ndarray]] = {}

    def arms(self) -> dict[str, str]:
        return {"left_arm": ARM}

    def cameras(self) -> dict[str, str]:
        return {"cam_head": "fixed above the table", "cam_left_wrist": "on the wrist of left_arm"}

    def actions(self) -> dict[str, ActionSpec]:
        return {name: ACTIONS[name] for name in ("move_ee", "set_gripper", "ego_move_up")}

    def manifest(self) -> Manifest:
        return Manifest({"left": Body("left", tuple(self.arms()), tuple(self.cameras()))})

    def tick_seconds(self) -> float:
        return 0.1

    def get_joint_positions(self, arm: str) -> list[float]:
        return [0.] * 6

    def get_ee_pose(self, arm: str) -> list[float]:
        return self.pose.copy()

    def get_gripper(self, arm: str) -> float:
        return self.opening

    def get_images(self) -> dict[str, np.ndarray]:
        self.views = {cam: _render(tuple(self.get_extrinsics(cam)[:3, 3]), (self.cube,)) for cam in self.cameras()}
        return {cam: view[0] for cam, view in self.views.items()}

    def get_depths(self) -> dict[str, np.ndarray]:
        return {cam: view[1] for cam, view in self.views.items()}

    def get_intrinsics(self, camera: str) -> np.ndarray:
        return _K

    def get_extrinsics(self, camera: str) -> np.ndarray:
        origin = (0., 0., 1.) if camera == "cam_head" else (self.pose[0], self.pose[1], self.pose[2] + 0.22)
        return _extrinsics(origin)

    def get_score(self) -> float:
        return float(self.is_success())

    def is_success(self) -> bool:
        return self.grasped and self.cube[2] >= _CUBE[2] + 0.099

    def get_steps(self) -> int:
        return self.steps

    def get_step_limit(self) -> None:
        return None

    def get_end_reason(self) -> None:
        return None

    def execute_action(self, actions: dict[str, dict[str, Any]]) -> dict[str, str]:
        action = actions["left_arm"]
        params = action["parameters"]
        match action["action_type"]:
            case "move_ee":
                self.pose = list(params["pose"])
            case "set_gripper":
                self.grasped = params["gripper"] == 0 and math.dist(self.pose[:3], self.cube) < 0.01
                self.opening = 0.55 if self.grasped else max(0.19, params["gripper"])
            case "ego_move_up":
                self.pose[2] += params["cm"] / 100
            case other:
                raise AssertionError(other)
        if self.grasped:
            self.cube = (self.pose[0], self.pose[1], self.pose[2])
        self.steps += 1
        return {"left_arm": "Completed."}

    def save_scene(self, path: Path) -> None:
        raise AssertionError("scene persistence is disabled")

    def load_scene(self, path: Path) -> None:
        raise AssertionError("a new session has no saved scene")

    def start(self) -> None:
        pass

    def close(self) -> None:
        pass

    def is_finished(self) -> bool:
        return self.stop.is_set()


def _send(kind: str, **params: Any) -> tuple[str, dict[str, Any]]:
    return "send_action", {"body": "left", "actions": {"left_arm": {"action_type": kind, "parameters": params}}}


_WAIT = ("wait_for_message", {"seconds": 5})
_SCRIPT = [
    [("hold", {"body": "left", "arm": "left_arm"}),
     ("send_to_node", {"node": "diff", "request": {"camera": "cam_head"}}), _WAIT],
    [_send("move_ee", pose=[*_CUBE, *_IDENTITY]), _WAIT],
    [_send("set_gripper", gripper=0.), _WAIT],
    [_send("ego_move_up", cm=10), _WAIT],
    [("send_to_node", {"node": "diff", "request": {"before_image": "robot/left/obs/0/cam_head.jpg",
                                                "after_image": "robot/left/obs/3/cam_head.jpg"}}), _WAIT],
    [("finish", {"outcome": "success", "reason": "grasped and lifted cube"})],
    [],
]


def _reply(root: Path, payload: bytes) -> bytes:
    """Record exactly what reached the model and stream one scripted assistant turn."""
    turn = len(list(root.glob("prompt-*.json")))
    request = json.loads(payload)
    assert request["stream"] and request["model"] == "scripted-worker"
    (root / f"prompt-{turn}.json").write_bytes(payload)
    calls = [
        {"index": i, "id": f"call_{turn}_{i}", "type": "function",
         "function": {"name": name, "arguments": json.dumps(args)}}
        for i, (name, args) in enumerate(_SCRIPT[turn])
    ]
    delta = {"tool_calls": calls} if calls else {"content": "grasped and lifted cube"}
    chunk = {"id": f"chat-{turn}", "model": request["model"], "object": "chat.completion.chunk", "created": 1,
             "choices": [{"index": 0, "delta": {"role": "assistant", **delta},
                          "finish_reason": "tool_calls" if calls else "stop"}]}
    return f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()


class _Completions(BaseHTTPRequestHandler):
    def __init__(self, *args: Any, root: Path) -> None:
        self.root = root
        super().__init__(*args)

    def do_POST(self) -> None:
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        body = _reply(self.root, self.rfile.read(int(self.headers["Content-Length"])))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _offline_node(root: Path, conn: Connection, launch: dict[str, Any]) -> None:
    """Only the HTTP transport changes when the OS forbids listening on loopback."""
    from openai import AsyncOpenAI

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=_reply(root, request.content))

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    with patch("emerge.models.factory.AsyncOpenAI", partial(AsyncOpenAI, http_client=client)):
        node_process_main(conn, launch)


@pytest.fixture
def model_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    for key in ("no_proxy", "NO_PROXY"):
        monkeypatch.setenv(key, "127.0.0.1,localhost")
    try:
        server = HTTPServer(("127.0.0.1", 0), partial(_Completions, root=tmp_path))
    except PermissionError:
        monkeypatch.setattr("emerge.runtime.process.node_process_main", partial(_offline_node, tmp_path))
        yield "http://127.0.0.1:1/v1"
        return
    with server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1"
        finally:
            server.shutdown()
            thread.join(2)
            assert not thread.is_alive()


@pytest.mark.asyncio
async def test_e2e_runtime_with_robot_agent_and_fake_simulation(
    tmp_path: Path, model_url: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The fake driver never replaces SIGINT. Only the main thread may install a signal handler.
    monkeypatch.setattr("robot.base.simulation.loop._take_back_sigint", lambda: None)
    workspace = tmp_path / "workspace"
    init_workspace(workspace)
    config_path = workspace / "config.json"
    config = json.loads(config_path.read_text())
    config["providers"]["openai"].update(base_url=model_url, api_key="local-only")
    config["model"].update(name="scripted-worker", api_mode="chat_completions")
    config["agent"].update(permission_mode="full", max_retries=0)
    config["runtime"]["stop_timeout"] = 2
    write_json(config_path, config)
    app = await Application.create(workspace, check_model=False)
    try:
        session, runtime = app.session_dir, app.runtime
        assert session is not None and runtime is not None
        driver = FakeRobotDriver()
        simulation = Thread(target=run_simulation, args=(driver, session), kwargs={"save_scene": False}, daemon=True)
        simulation.start()
        try:
            async with asyncio.timeout(15):
                while not (session / "robot/status.json").is_file():
                    assert simulation.is_alive()
                    await asyncio.sleep(0.02)
                run = await runtime.start_run(Graph())
                write_json(graph_file(session, run.run_id), {"format": "emerge.graph-spec/v1", "nodes": {
                    "diff": {"type": "before_after", "params": {"body": "left"}},
                    "worker": {"type": "robot_agent", "params": {"body": "left", "task": "Lift the red cube."},
                               "connected": ["diff"]}}})
                await runtime.commit_graph_file(run.run_id)
                while (report := await runtime.status(run.run_id)).run.status != "idle":
                    await asyncio.sleep(0.04)
            nodes = {node.node_id: node for node in report.nodes}
            folders = {name: node_dir(session, run.run_id, name, node.instance_id) for name, node in nodes.items()}
            for name, outcome, exchange in (("worker", "success", "\u21d0 diff"), ("diff", "done", "\u21d2 worker")):
                log = (folders[name] / "node.log").read_text()
                assert (nodes[name].state, nodes[name].outcome) == ("finished", outcome), log[-3000:]
                assert f"{exchange} \u00b7 message" in log and f"finished \u00b7 {outcome}" in log
            assert driver.steps == 3 and driver.is_success()
            assert driver.cube == pytest.approx((*_CUBE[:2], _CUBE[2] + 0.1))
            images = {p.parent.name: p for p in (folders["diff"] / "comparisons").glob("*/comparison.png")}
            req, = [key for key in images if key.startswith("req_")]
            assert set(images) == {"0_1", "1_2", "2_3", req}
            delivered: dict[str, bytes] = {}
            for prompt in sorted(tmp_path.glob("prompt-*.json")):
                for message in json.loads(prompt.read_bytes())["messages"]:
                    parts = message.get("content")
                    if message["role"] != "user" or not isinstance(parts, list):
                        continue
                    text = "\n".join(p["text"] for p in parts if p["type"] == "text")
                    if not text.startswith("[From diff]\nTicks "):
                        continue
                    for part in parts:
                        if part["type"] == "image_url":
                            delivered[text] = base64.b64decode(part["image_url"]["url"].split(",", 1)[1], validate=True)
            for key, ticks in (("0_1", "0 -> 1"), ("1_2", "1 -> 2"), ("2_3", "2 -> 3"), (req, "0 -> 3")):
                with Image.open(images[key]) as image:
                    assert image.format == "PNG" and image.mode == "RGB"
                    image.load()
                text, = [t for t in delivered if t.startswith(f"[From diff]\nTicks {ticks}:")]
                assert delivered[text] == images[key].read_bytes()
                if key == "1_2":
                    assert "(contact, ~3.9cm)" in text
                if key == "2_3":
                    assert "(holding, ~3.9cm)" in text
                if key in ("2_3", req):
                    assert "estimated scene displacement" in text
        finally:
            driver.stop.set()
            simulation.join(2)
            assert not simulation.is_alive()
    finally:
        await app.aclose()
