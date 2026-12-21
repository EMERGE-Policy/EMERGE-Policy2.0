# -*- coding: utf-8 -*-
"""Tests for the action_review node: pose and gripper arithmetic, frame difference, and one live review run."""

from __future__ import annotations

import asyncio
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image

from emerge.graph.messages import Peer, Ref
from emerge.nodes import NODE_TYPES
from emerge.nodes.action_review.compare import compare_arm, compare_frames, pose_distance
from emerge.nodes.action_review.node import ActionReviewNode

ARM_DESCRIPTION = (
    "ARX X5 arm: 6 joints, parallel gripper. The gripper reads 1 fully open; closed on nothing it reads about "
    "0.19, not 0; closed on something it reads more."
)


def _pose(x: float = 0.0, y: float = 0.0, z: float = 1.0, yaw_deg: float = 0.0) -> list[float]:
    half = math.radians(yaw_deg) / 2.0
    return [x, y, z, math.cos(half), 0.0, 0.0, math.sin(half)]


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2), encoding="utf-8")


def _write_body(session_dir: Path, body: str = "left") -> None:
    _write_json(session_dir / "robot" / body / "body.json", {
        "base_pose": None,
        "arms": {"left_arm": ARM_DESCRIPTION},
        "cameras": {
            "cam_head": "fixed, above and behind the table",
            "cam_left_wrist": "on the wrist of left_arm, looking along the fingers",
        },
        "actions": {
            "move_ee": "pose: [x, y, z, qw, qx, qy, qz]",
            "set_gripper": "gripper: 0..1",
            "go_home": "open_gripper: boolean, optional",
        },
        "grippers": {"left_arm": []},
    })


def _write_action(session_dir: Path, action: dict[str, Any] | None, body: str = "left") -> None:
    _write_json(session_dir / "robot" / body / "action.json", {
        "left_arm": {
            "holder": {"run": "run_1", "node": "operator"},
            "action": action,
        }
    })


_INTRINSICS = [[100.0, 0.0, 100.0], [0.0, 100.0, 100.0], [0.0, 0.0, 1.0]]
_EXTRINSICS = [[1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0], [0.0, 0.0, 1.0, 0.0], [0.0, 0.0, 0.0, 1.0]]


def _camera_files(
    root: Path, tick: int, rgb: np.ndarray, depth: np.ndarray | None = None
) -> dict[str, Any]:
    folder = root / "obs" / str(tick)
    folder.mkdir(parents=True, exist_ok=True)
    image_path = folder / "cam_head.jpg"
    Image.fromarray(rgb, mode="RGB").save(image_path)
    camera: dict[str, Any] = {
        "image": str(image_path),
        "depth": None,
        "intrinsics": _INTRINSICS,
        "extrinsics": _EXTRINSICS,
    }
    if depth is not None:
        depth_path = folder / "cam_head_depth.npz"
        np.savez(depth_path, depth=np.asarray(depth, dtype=np.float32))
        camera["depth"] = str(depth_path)
    return camera


def _write_snapshot(
    session_dir: Path,
    tick: int,
    pose: list[float],
    gripper: float,
    rgb: np.ndarray,
    depth: np.ndarray | None,
    body: str = "left",
) -> None:
    folder = session_dir / "robot" / body / "obs" / str(tick)
    folder.mkdir(parents=True, exist_ok=True)
    image_rel = f"robot/{body}/obs/{tick}/cam_head.jpg"
    depth_rel = f"robot/{body}/obs/{tick}/cam_head_depth.npz" if depth is not None else None
    Image.fromarray(rgb, mode="RGB").save(session_dir / image_rel)
    camera: dict[str, Any] = {
        "image": image_rel,
        "depth": depth_rel,
        "intrinsics": _INTRINSICS,
        "extrinsics": _EXTRINSICS,
    }
    if depth is not None:
        np.savez(session_dir / depth_rel, depth=np.asarray(depth, dtype=np.float32))
    _write_json(folder / "observation.json", {"tick": tick, "cameras": {"cam_head": camera}, "extra": {}})
    _write_json(folder / "state.json", {
        "tick": tick,
        "arms": {"left_arm": {"joint_positions": [0.0] * 6, "ee_pose": pose, "gripper": gripper}},
    })


def _object_frames() -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    before_rgb = np.full((200, 200, 3), 80, dtype=np.uint8)
    before_rgb[88:112, 80:104] = [220, 60, 60]
    before_depth = np.full((200, 200), 1.0, dtype=np.float32)
    before_depth[88:112, 80:104] = 0.8
    after_rgb = np.full((200, 200, 3), 80, dtype=np.uint8)
    after_rgb[88:112, 90:114] = [220, 60, 60]
    after_depth = np.full((200, 200), 1.0, dtype=np.float32)
    after_depth[88:112, 90:114] = 0.75
    return before_rgb, before_depth, after_rgb, after_depth


def test_action_review_is_registered_builtin() -> None:
    assert ActionReviewNode in NODE_TYPES
    assert ActionReviewNode.name == "action_review"
    assert ActionReviewNode.acts_on_environment is False
    assert ActionReviewNode.outcomes == ("done",)


def test_pose_distance_and_target_error() -> None:
    before = _pose(0.0, 0.0, 1.0)
    after = _pose(0.03, 0.04, 1.0, yaw_deg=90.0)
    moved_cm, turned_deg = pose_distance(before, after)
    assert moved_cm == pytest.approx(5.0, abs=1e-6)
    assert turned_deg == pytest.approx(90.0, abs=1e-5)
    target = _pose(0.03, 0.04, 1.0, yaw_deg=92.0)
    action = {
        "id": "act_1",
        "run": "run_1",
        "action_type": "move_ee",
        "parameters": {"pose": target, "gripper": 0.0},
        "status": "completed",
        "result": "Ran move_ee on left_arm.",
    }
    review = compare_arm(
        "left_arm",
        {"ee_pose": before, "gripper": 1.0},
        {"ee_pose": after, "gripper": 0.19},
        action,
        ARM_DESCRIPTION,
    )
    assert review.moved_cm == pytest.approx(5.0, abs=1e-6)
    assert review.rotated_deg == pytest.approx(90.0, abs=1e-5)
    assert review.target_position_error_cm == pytest.approx(0.0, abs=1e-6)
    assert review.target_rotation_error_deg == pytest.approx(2.0, abs=1e-5)
    assert review.action is not None and review.action["action_type"] == "move_ee"
    assert review.gripper is not None
    assert review.gripper.command == 0.0
    assert review.gripper.closing is True
    assert review.gripper.holding is False
    assert review.gripper.empty_reading == pytest.approx(0.19)


def test_closing_reading_tells_empty_from_held() -> None:
    close = {
        "id": "act_2",
        "run": "run_1",
        "action_type": "set_gripper",
        "parameters": {"gripper": 0.0},
        "status": "completed",
    }
    empty = compare_arm(
        "left_arm",
        {"ee_pose": _pose(), "gripper": 1.0},
        {"ee_pose": _pose(), "gripper": 0.19},
        close,
        ARM_DESCRIPTION,
    )
    held = compare_arm(
        "left_arm",
        {"ee_pose": _pose(), "gripper": 1.0},
        {"ee_pose": _pose(), "gripper": 0.36},
        close,
        ARM_DESCRIPTION,
    )
    partial = compare_arm(
        "left_arm",
        {"ee_pose": _pose(), "gripper": 1.0},
        {"ee_pose": _pose(), "gripper": 0.4},
        {
            "id": "act_3",
            "run": "run_1",
            "action_type": "set_gripper",
            "parameters": {"gripper": 0.4},
            "status": "completed",
        },
        ARM_DESCRIPTION,
    )
    assert empty.gripper is not None and empty.gripper.holding is False
    assert held.gripper is not None and held.gripper.holding is True
    assert partial.gripper is not None and partial.gripper.closing is True
    assert partial.gripper.holding is None


def test_compare_frames_finds_moved_patch_and_depth_shift(tmp_path: Path) -> None:
    before_rgb, before_depth, after_rgb, after_depth = _object_frames()
    before_camera = _camera_files(tmp_path / "before", 0, before_rgb, before_depth)
    after_camera = _camera_files(tmp_path / "after", 5, after_rgb, after_depth)
    body = {"grippers": {"left_arm": []}}
    before_state = {"arms": {"left_arm": {"ee_pose": _pose(0.0, 0.0, 1.0), "gripper": 1.0}}}
    after_state = {"arms": {"left_arm": {"ee_pose": _pose(0.05, 0.0, 1.0), "gripper": 0.19}}}
    result = compare_frames(
        "cam_head", body, before_state, after_state, before_camera, after_camera,
        focus_before=[[0.0, 0.0, 1.0]], focus_after=[[0.05, 0.0, 1.0]],
    )
    assert result.changed_pixels > 200
    assert result.regions
    assert result.regions[0].left <= 81
    assert result.regions[0].right >= 112
    assert result.median_abs_depth_change_cm is not None
    assert result.median_abs_depth_change_cm > 1.0
    assert result.mask is not None and result.mask.any()
    assert result.fraction > 0.0


def test_compare_frames_reports_no_change_for_identical_frames(tmp_path: Path) -> None:
    before_rgb, before_depth, _, _ = _object_frames()
    before_camera = _camera_files(tmp_path / "before", 0, before_rgb, before_depth)
    after_camera = _camera_files(tmp_path / "after", 5, before_rgb, before_depth)
    body = {"grippers": {"left_arm": []}}
    state = {"arms": {"left_arm": {"ee_pose": _pose(0.0, 0.0, 1.0), "gripper": 1.0}}}
    result = compare_frames(
        "cam_head", body, state, state, before_camera, after_camera,
        focus_before=[[0.0, 0.0, 1.0]], focus_after=[[0.0, 0.0, 1.0]],
    )
    assert result.changed_pixels == 0
    assert result.regions == ()
    assert result.median_abs_depth_change_cm is None


class _FakeContext:
    """Enough of NodeContext for one review run: one connected operator and a place to write refs."""

    def __init__(self, session_dir: Path) -> None:
        self.session_dir = session_dir
        self.node_id = "review"
        self.instance_id = "review_1"
        self.run_id = "run_1"
        self.artifacts_dir = session_dir / "runs" / self.run_id / "nodes" / self.node_id / self.instance_id
        self.nodes = [Peer(node="operator", type="robot_agent", state="running", description="works left")]
        self.sent: list[dict[str, Any]] = []
        self.sent_event = asyncio.Event()
        self.waited_event = asyncio.Event()

    def peers(self) -> tuple[Peer, ...]:
        return tuple(self.nodes)

    async def wait_for_run_permission(self) -> bool:
        return True

    async def wait_for_message(self, timeout: float) -> bool:
        self.waited_event.set()
        await asyncio.sleep(min(timeout, 0.005))
        return False

    async def take_messages(self) -> tuple[object, ...]:
        return ()

    def ref_dir(self, ref: Ref) -> Path:
        return (
            self.session_dir / "runs" / self.run_id / "nodes" / ref.producer / ref.producer_instance
            / ref.folder / ref.key
        )

    async def send_message(self, to: str, *, text: str | None = None, refs: Any = ()) -> Any:
        self.sent.append({"to": to, "text": text, "refs": tuple(refs)})
        self.sent_event.set()
        return None


def test_action_review_reviews_a_new_snapshot_and_stays_quiet_on_no_change(tmp_path: Path) -> None:
    session_dir = tmp_path / "session"
    _write_body(session_dir)
    _write_action(session_dir, None)
    before_rgb, before_depth, after_rgb, after_depth = _object_frames()
    start_pose = _pose(0.0, 0.0, 1.0)
    end_pose = _pose(0.05, 0.0, 1.0)
    _write_snapshot(session_dir, 0, start_pose, 1.0, before_rgb, before_depth)

    async def scenario() -> None:
        ctx = _FakeContext(session_dir)
        node = ActionReviewNode(ActionReviewNode.Params(body="left"))
        task = asyncio.create_task(node.run(ctx))
        await asyncio.wait_for(ctx.waited_event.wait(), 1.0)
        action = {
            "id": "act_move_1",
            "run": "run_1",
            "action_type": "move_ee",
            "parameters": {"pose": end_pose, "gripper": 0.0},
            "status": "completed",
            "result": "Ran move_ee on left_arm.",
        }
        _write_action(session_dir, action)
        _write_snapshot(session_dir, 5, end_pose, 0.19, after_rgb, after_depth)
        await asyncio.wait_for(ctx.sent_event.wait(), 1.0)
        assert len(ctx.sent) == 1
        sent = ctx.sent[0]
        assert sent["to"] == "operator"
        text = sent["text"]
        assert "tick 0 -> 5" in text
        assert "moved 5.00 cm" in text
        assert "target error 0.00 cm / 0.00 deg" in text
        assert "closed on nothing (empty-close reading 0.19)" in text
        assert "px changed" in text
        assert len(sent["refs"]) == 1
        ref = sent["refs"][0]
        image_path = ctx.ref_dir(ref) / "review.png"
        assert image_path.is_file()
        with Image.open(image_path) as image:
            assert image.size == (200, 200)
        # A new snapshot with the same state, action and pixels has nothing to report and sends nothing.
        ctx.sent_event.clear()
        _write_snapshot(session_dir, 6, end_pose, 0.19, after_rgb, after_depth)
        await asyncio.sleep(0.05)
        assert len(ctx.sent) == 1
        ctx.nodes = [Peer(node="operator", type="robot_agent", state="ended", outcome="done")]
        outcome = await asyncio.wait_for(task, 1.0)
        assert outcome.name == "done"
        assert "reviewed 1 snapshot" in (outcome.reason or "")

    asyncio.run(scenario())
