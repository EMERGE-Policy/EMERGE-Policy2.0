"""End-to-end and geometric tests for `RobotClient.preview_grasp` and the `preview_grasp` library tool."""

from __future__ import annotations

import asyncio
import json
import math
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw
import pytest

from emerge.agent.state import TurnContext
from emerge.application import Application
from emerge.config import (
    AgentConfig,
    ModelConfig,
    ModelLimit,
    OpenAIProviderConfig,
    ProvidersConfig,
    RuntimeConfig,
    WorkspaceConfig,
)
from emerge.graph.graph import Graph
from emerge.graph.patch import GraphPatch
from emerge.tools_library.robot import preview_grasp
from robot.base.client.robot_client import RobotClient
from robot.base.errors import RobotError
from robot.base.protocol.fileio import write_json
from robot.base.protocol.frames import matrix_pose
from robot.base.protocol.paths import body_dir, body_path, depth_path, image_path, robot_dir
from robot.base.protocol.snapshots import ArmState, Camera, Episode, Observation, Snapshot, State, publish_all


class _Deps:
    def __init__(self, session_dir: Path, run_id: str = "run-1", node_id: str = "test_node") -> None:
        self.session_dir = session_dir
        self.run_id = run_id
        self.node_id = node_id


def _look_at_extrinsics(eye: np.ndarray, target: np.ndarray) -> np.ndarray:
    """Camera-to-body 4x4 matrix using OpenCV optical axes (x right, y down, z forward)."""
    z_axis = target - eye
    z_axis = z_axis / np.linalg.norm(z_axis)
    world_up = np.array([0.0, 0.0, 1.0])
    x_axis = np.cross(z_axis, world_up)
    if np.linalg.norm(x_axis) < 1e-6:
        x_axis = np.array([1.0, 0.0, 0.0])
    x_axis = x_axis / np.linalg.norm(x_axis)
    y_axis = np.cross(z_axis, x_axis)
    mat = np.eye(4)
    mat[:3, 0] = x_axis
    mat[:3, 1] = y_axis
    mat[:3, 2] = z_axis
    mat[:3, 3] = eye
    return mat


def _render_tabletop_snapshot(
    session_dir: Path,
    *,
    tick: int = 0,
    with_depth: bool = True,
) -> dict[str, Any]:
    """Create a synthetic body snapshot with rendered RGB and depth for cam_head & cam_left_wrist."""
    body = "left"
    rdir = robot_dir(session_dir)
    bdir = body_dir(rdir, body)
    bdir.mkdir(parents=True, exist_ok=True)
    write_json(
        body_path(bdir),
        {
            "base_pose": [-0.3, -0.45, 0.765, 0.70710678, 0.0, 0.0, 0.70710678],
            "arms": {"left_arm": "ARX X5 arm: x out through fingers, y closing, z = x cross y."},
            "cameras": {
                "cam_head": "fixed, above and behind the table",
                "cam_left_wrist": "on the wrist of left_arm",
            },
            "actions": {
                "move_ee": "pose: [x, y, z, qw, qx, qy, qz] in body frame, metres",
                "set_gripper": "gripper: 0..1",
            },
        },
    )

    width, height = 640, 480
    intrinsics = [[420.0, 0.0, 320.0], [0.0, 420.0, 240.0], [0.0, 0.0, 1.0]]
    cameras_spec = {
        "cam_head": _look_at_extrinsics(np.array([0.05, -0.15, 0.55]), np.array([0.42, 0.0, 0.02])),
        "cam_left_wrist": _look_at_extrinsics(np.array([0.42, -0.02, 0.34]), np.array([0.42, 0.0, 0.04])),
    }

    bowl_center = np.array([0.42, 0.0, 0.0])
    bowl_r_outer = 0.075
    bowl_r_inner = 0.062
    bowl_h = 0.06

    cameras_meta: dict[str, Camera] = {}
    for cam_name, cam_to_body in cameras_spec.items():
        body_to_cam = np.linalg.inv(cam_to_body)
        fx, _, cx = intrinsics[0]
        _, fy, cy = intrinsics[1]

        uu, vv = np.meshgrid(np.arange(width, dtype=float), np.arange(height, dtype=float))
        dirs_cam = np.stack([(uu - cx) / fx, (vv - cy) / fy, np.ones_like(uu)], axis=-1)
        dirs_body = dirs_cam @ cam_to_body[:3, :3].T
        origin = cam_to_body[:3, 3]

        t_table = np.where(dirs_body[..., 2] < -1e-4, -origin[2] / dirs_body[..., 2], np.nan)
        t_best = np.where(t_table > 0, t_table, np.inf)

        dx, dy = dirs_body[..., 0], dirs_body[..., 1]
        ox, oy = origin[0] - bowl_center[0], origin[1] - bowl_center[1]
        a = dx * dx + dy * dy
        b = 2.0 * (ox * dx + oy * dy)
        c_out = ox * ox + oy * oy - bowl_r_outer * bowl_r_outer
        disc = b * b - 4.0 * a * c_out
        hit_mask = (a > 1e-9) & (disc >= 0)
        safe_a = np.where(hit_mask, 2.0 * a, 1.0)
        sqrt_disc = np.sqrt(np.maximum(disc, 0.0))
        for sign in (-1.0, 1.0):
            t_cyl = np.where(hit_mask, (-b + sign * sqrt_disc) / safe_a, np.inf)
            z_hit = origin[2] + t_cyl * dirs_body[..., 2]
            valid_cyl = (t_cyl > 0) & (z_hit >= 0.0) & (z_hit <= bowl_h)
            t_best = np.where(valid_cyl & (t_cyl < t_best), t_cyl, t_best)

        t_rim = np.where(dirs_body[..., 2] < -1e-4, (bowl_h - origin[2]) / dirs_body[..., 2], np.inf)
        rx = ox + t_rim * dx
        ry = oy + t_rim * dy
        rr = np.hypot(rx, ry)
        valid_rim = (t_rim > 0) & (rr >= bowl_r_inner) & (rr <= bowl_r_outer)
        t_best = np.where(valid_rim & (t_rim < t_best), t_rim, t_best)

        img = Image.new("RGB", (width, height), (212, 205, 195))
        draw = ImageDraw.Draw(img)
        draw.rectangle([0, 0, width, 90], fill=(165, 175, 185))

        def proj(pt: np.ndarray) -> tuple[float, float]:
            pc = (body_to_cam @ np.append(pt, 1.0))[:3]
            return float(fx * pc[0] / pc[2] + cx), float(fy * pc[1] / pc[2] + cy)

        angles = np.linspace(0, 2 * np.pi, 72, endpoint=False)
        outer_top = [proj(bowl_center + [bowl_r_outer * np.cos(a), bowl_r_outer * np.sin(a), bowl_h]) for a in angles]
        outer_bot = [proj(bowl_center + [bowl_r_outer * np.cos(a), bowl_r_outer * np.sin(a), 0.0]) for a in angles]
        inner_top = [proj(bowl_center + [bowl_r_inner * np.cos(a), bowl_r_inner * np.sin(a), bowl_h]) for a in angles]
        draw.polygon(outer_bot, fill=(175, 70, 55))
        draw.polygon(outer_top, fill=(215, 95, 75))
        draw.polygon(inner_top, fill=(140, 55, 45))

        img_file = image_path(bdir, tick, cam_name)
        img_file.parent.mkdir(parents=True, exist_ok=True)
        img.save(img_file, quality=95)

        depth_rel: str | None = None
        if with_depth:
            depth_arr = np.where(np.isfinite(t_best), t_best, np.nan).astype(np.float32)
            depth_file = depth_path(bdir, tick, cam_name)
            np.savez_compressed(depth_file, depth=depth_arr)
            depth_rel = depth_file.relative_to(session_dir).as_posix()

        cameras_meta[cam_name] = Camera(
            image=img_file.relative_to(session_dir).as_posix(),
            depth=depth_rel,
            intrinsics=intrinsics,
            extrinsics=cam_to_body.tolist(),
        )

    snapshot = Snapshot(
        state=State(
            tick=tick,
            arms={
                "left_arm": ArmState(
                    joint_positions=[0.0, 0.3, -0.6, 0.0, 0.3, 0.0],
                    ee_pose=[0.25, 0.0, 0.35, 0.70710678, 0.0, 0.70710678, 0.0],
                    gripper=1.0,
                )
            },
        ),
        observation=Observation(tick=tick, cameras=cameras_meta, extra={"instruction": "grasp the bowl rim"}),
    )
    publish_all(rdir, {body: snapshot}, Episode(score=0.0, success=False, ended=False, end_reason=None, steps=0, step_limit=800))
    return {"bowl_center": bowl_center, "bowl_r_outer": bowl_r_outer, "bowl_r_inner": bowl_r_inner, "bowl_h": bowl_h}


def _top_down_rim_pose(point: np.ndarray, center: np.ndarray) -> list[float]:
    """Construct a top-down grasp pose: x straight down, y pointing toward bowl center."""
    x = np.array([0.0, 0.0, -1.0])
    y = np.array([center[0] - point[0], center[1] - point[1], 0.0])
    y = y / np.linalg.norm(y)
    m = np.eye(4)
    m[:3, 0] = x
    m[:3, 1] = y
    m[:3, 2] = np.cross(x, y)
    m[:3, 3] = point
    return matrix_pose(m)


def test_preview_grasp_roundtrip_and_depth_status(tmp_path: Path) -> None:
    scene = _render_tabletop_snapshot(tmp_path, tick=0, with_depth=True)
    client = RobotClient(tmp_path, "left")
    obs = client.read_observation()
    assert obs is not None
    cam_head_img = obs["cameras"]["cam_head"]["image"]

    rim_r = 0.5 * (scene["bowl_r_outer"] + scene["bowl_r_inner"])
    rim_pt = scene["bowl_center"] + np.array([-rim_r, 0.0, scene["bowl_h"]])
    extr = np.asarray(obs["cameras"]["cam_head"]["extrinsics"])
    intr = obs["cameras"]["cam_head"]["intrinsics"]
    p_cam = (np.linalg.inv(extr) @ np.append(rim_pt, 1.0))[:3]
    u_true = intr[0][0] * p_cam[0] / p_cam[2] + intr[0][2]
    v_true = intr[1][1] * p_cam[1] / p_cam[2] + intr[1][2]

    located = client.locate_pixels(cam_head_img, [[u_true, v_true]])
    pt = np.asarray(located["points"][0]["point"], dtype=float)
    assert np.linalg.norm(pt - rim_pt) < 0.002

    pose = _top_down_rim_pose(pt, scene["bowl_center"])
    preview = client.preview_grasp(cam_head_img, pose, gripper=1.0)
    assert preview["camera"] == "cam_head"
    assert preview["in_frame"] is True
    assert preview["target"]["status"] == "on_surface"
    assert abs(preview["target"]["clearance"]) < 1e-3
    assert math.hypot(preview["target"]["pixel"][0] - u_true, preview["target"]["pixel"][1] - v_true) < 1e-3
    assert len(preview["segments"]) == 7

    above_pose = list(pose)
    above_pose[2] += 0.12
    above = client.preview_grasp(cam_head_img, above_pose, gripper=1.0)
    assert above["target"]["status"] == "clear"
    assert above["target"]["clearance"] > 0.08

    sunk_pose = list(pose)
    sunk_pose[2] = -0.08
    sunk = client.preview_grasp(cam_head_img, sunk_pose, gripper=1.0)
    assert sunk["target"]["status"] == "occluded"
    assert sunk["target"]["clearance"] < -0.05
    assert any(seg["occluded"] for seg in sunk["segments"])

    closed = client.preview_grasp(cam_head_img, pose, gripper=0.0)
    assert closed["keypoints"]["left_tip"]["pixel"] == pytest.approx(closed["keypoints"]["right_tip"]["pixel"], abs=1e-6)
    assert math.dist(preview["keypoints"]["left_tip"]["pixel"], preview["keypoints"]["right_tip"]["pixel"]) > 10.0


def test_preview_grasp_edge_cases_and_validation(tmp_path: Path) -> None:
    scene = _render_tabletop_snapshot(tmp_path, tick=0, with_depth=True)
    client = RobotClient(tmp_path, "left")
    obs = client.read_observation()
    assert obs is not None
    cam_head_img = obs["cameras"]["cam_head"]["image"]
    cam_wrist_img = obs["cameras"]["cam_left_wrist"]["image"]

    # Wrist camera preview works with accurate on_surface status.
    rim_pose = _top_down_rim_pose(scene["bowl_center"] + np.array([-0.068, 0.0, scene["bowl_h"]]), scene["bowl_center"])
    wrist_preview = client.preview_grasp(cam_wrist_img, rim_pose, gripper=0.85)
    assert wrist_preview["camera"] == "cam_left_wrist"
    assert wrist_preview["in_frame"] is True
    assert wrist_preview["target"]["status"] == "on_surface"

    outside = client.preview_grasp(cam_head_img, [0.42, 5.0, 0.05, 1.0, 0.0, 0.0, 0.0], gripper=0.5)
    assert outside["in_frame"] is False
    assert outside["target"]["status"] == "outside"

    behind = client.preview_grasp(cam_head_img, [-1.0, -1.0, 2.0, 1.0, 0.0, 0.0, 0.0], gripper=0.5)
    assert behind["in_frame"] is False
    assert behind["target"]["status"] == "behind_camera"
    assert behind["target"]["pixel"] is None

    # Near-plane clipping when wrist is behind camera while grasp target stays in front.
    cam_pose = np.asarray(obs["cameras"]["cam_head"]["extrinsics"], dtype=float)
    cam_pos = cam_pose[:3, 3]
    cam_fwd = cam_pose[:3, 2]
    near_target = cam_pos + 0.05 * cam_fwd  # 5 cm in front of camera; wrist at -9.5 cm is behind camera
    clip_m = np.eye(4)
    clip_m[:3, 0] = cam_fwd
    clip_m[:3, 1] = cam_pose[:3, 0]
    clip_m[:3, 2] = np.cross(clip_m[:3, 0], clip_m[:3, 1])
    clip_m[:3, 3] = near_target
    clipped = client.preview_grasp(cam_head_img, matrix_pose(clip_m), gripper=1.0)
    assert clipped["in_frame"] is True
    assert clipped["keypoints"]["wrist"]["status"] == "behind_camera"
    assert any(seg["name"] == "wrist_stem" for seg in clipped["segments"])

    # Pixel boundary: u = width - 1 is valid; u = width - 0.6 is outside (no IndexError).
    intr = obs["cameras"]["cam_head"]["intrinsics"]
    fx, _, cx = intr[0]
    _, fy, cy = intr[1]
    for u_test, expected_status in ((639.0, "clear"), (639.4, "outside")):
        p_cam = np.array([(u_test - cx) * 0.25 / fx, (240.0 - cy) * 0.25 / fy, 0.25, 1.0])
        p_body = (cam_pose @ p_cam)[:3]
        bd_pose = [float(p_body[0]), float(p_body[1]), float(p_body[2]), 1.0, 0.0, 0.0, 0.0]
        res = client.preview_grasp(cam_head_img, bd_pose, gripper=0.5)
        assert res["target"]["status"] == expected_status

    # Validation errors including bool/str/non-numeric inputs.
    for bad_pose in (
        [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        [0.0, 0.0, 0.0, 1.0, 0.0, 0.0],
        "1234567",
        [True, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0],
        ["bad", 0.0, 0.0, 1.0, 0.0, 0.0, 0.0],
        [0.0, 0.0, float("nan"), 1.0, 0.0, 0.0, 0.0],
    ):
        with pytest.raises(RobotError):
            client.preview_grasp(cam_head_img, bad_pose, gripper=1.0)  # type: ignore[arg-type]
    for bad_gripper in (1.5, -0.1, True, "0.5", float("inf")):
        with pytest.raises(RobotError):
            client.preview_grasp(cam_head_img, [0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0], gripper=bad_gripper)  # type: ignore[arg-type]
    with pytest.raises(RobotError):
        client.preview_grasp(tmp_path / "not_a_snapshot.jpg", [0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0])


def test_preview_grasp_tool_modes_and_nan_depth(tmp_path: Path) -> None:
    # 1. With depth -> 3 panels (full RGB + zoom RGB + zoom depth), no tick leaked, plus occluded diagnostics.
    scene = _render_tabletop_snapshot(tmp_path / "with_depth", tick=0, with_depth=True)
    pose = _top_down_rim_pose(scene["bowl_center"] + np.array([-0.068, 0.0, scene["bowl_h"]]), scene["bowl_center"])
    ctx_d = TurnContext.create(tmp_path / "with_depth", deps=_Deps(tmp_path / "with_depth"))
    res_d = asyncio.run(
        preview_grasp.invoke(
            {"body": "left", "image": "robot/left/obs/0/cam_head.jpg", "pose": pose, "gripper": 1.0},
            ctx_d,
        )
    )
    assert not res_d.is_error
    payload_d = json.loads(res_d.content)
    assert "tick" not in payload_d
    assert payload_d["in_frame"] is True
    assert payload_d["target"]["status"] == "on_surface"
    assert payload_d["occluded_parts"] == []
    with Image.open((tmp_path / "with_depth") / res_d.images[0]) as im_d:
        # 3 panels: each cell is 640 wide plus 2 * GAP(8) = 1936
        assert im_d.size[0] == 3 * 640 + 2 * 8

    # Occluded tool output reports fingers and occluded_parts cleanly.
    bad_pose = list(pose)
    bad_pose[2] = -0.06
    res_occ = asyncio.run(
        preview_grasp.invoke(
            {"body": "left", "image": "robot/left/obs/0/cam_head.jpg", "pose": bad_pose, "gripper": 1.0},
            ctx_d,
        )
    )
    assert not res_occ.is_error
    payload_occ = json.loads(res_occ.content)
    assert payload_occ["target"]["status"] == "occluded"
    assert payload_occ["fingers"]["left_tip"]["status"] == "occluded"
    assert "left_finger" in payload_occ["occluded_parts"]

    # Out-of-frame target yields a single full-frame panel (no zoom crop).
    res_out = asyncio.run(
        preview_grasp.invoke(
            {"body": "left", "image": "robot/left/obs/0/cam_head.jpg", "pose": [0.42, 5.0, 0.05, 1.0, 0.0, 0.0, 0.0], "gripper": 0.5},
            ctx_d,
        )
    )
    assert not res_out.is_error
    payload_out = json.loads(res_out.content)
    assert payload_out["in_frame"] is False
    assert payload_out["target"]["status"] == "outside"
    with Image.open((tmp_path / "with_depth") / res_out.images[0]) as im_out:
        assert im_out.size[0] == 640

    # 2. Without depth -> 2 panels (full RGB + zoom RGB), accurate outside detection on both target and fingers.
    _render_tabletop_snapshot(tmp_path / "no_depth", tick=0, with_depth=False)
    ctx_n = TurnContext.create(tmp_path / "no_depth", deps=_Deps(tmp_path / "no_depth"))
    res_n = asyncio.run(
        preview_grasp.invoke(
            {"body": "left", "image": "robot/left/obs/0/cam_head.jpg", "pose": pose, "gripper": 0.8},
            ctx_n,
        )
    )
    assert not res_n.is_error
    payload_n = json.loads(res_n.content)
    assert payload_n["target"]["status"] == "unknown"
    assert payload_n["in_frame"] is True
    with Image.open((tmp_path / "no_depth") / res_n.images[0]) as im_n:
        assert im_n.size[0] == 2 * 640 + 8

    res_n_out = asyncio.run(
        preview_grasp.invoke(
            {"body": "left", "image": "robot/left/obs/0/cam_head.jpg", "pose": [0.42, 5.0, 0.05, 1.0, 0.0, 0.0, 0.0], "gripper": 0.5},
            ctx_n,
        )
    )
    payload_n_out = json.loads(res_n_out.content)
    assert payload_n_out["in_frame"] is False
    assert payload_n_out["target"]["status"] == "outside"
    assert payload_n_out["fingers"]["left_tip"]["status"] == "outside"

    # 3. NaN depth at target pixel -> status "unknown", depth panel still renders cleanly.
    nan_dir = tmp_path / "nan_depth"
    _render_tabletop_snapshot(nan_dir, tick=0, with_depth=True)
    nan_npz = nan_dir / "robot" / "left" / "obs" / "0" / "cam_head_depth.npz"
    with np.load(nan_npz) as archive:
        arr = archive["depth"].copy()
    arr[:, :] = np.nan
    np.savez_compressed(nan_npz, depth=arr)
    ctx_nan = TurnContext.create(nan_dir, deps=_Deps(nan_dir))
    res_nan = asyncio.run(
        preview_grasp.invoke(
            {"body": "left", "image": "robot/left/obs/0/cam_head.jpg", "pose": pose, "gripper": 1.0},
            ctx_nan,
        )
    )
    assert not res_nan.is_error
    assert json.loads(res_nan.content)["target"]["status"] == "unknown"


def _start_mock_openai_server(pose: list[float]) -> tuple[ThreadingHTTPServer, dict[str, Any]]:
    """Run a local streaming OpenAI chat_completions server for main_agent and robot_agent subprocesses."""
    state: dict[str, Any] = {"step": 0, "preview_images_seen": [], "preview_payload": None}
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            messages = body.get("messages", [])
            system_text = "\n".join(
                m.get("content", "") if isinstance(m.get("content"), str) else ""
                for m in messages
                if m.get("role") == "system"
            )
            is_robot = "robot agent of EMERGE" in system_text

            if not is_robot:
                chunks = [
                    {"id": "chatcmpl-m", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"role": "assistant", "content": "OK"}, "finish_reason": None}]},
                    {"id": "chatcmpl-m", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}},
                ]
            else:
                with lock:
                    state["step"] += 1
                    step = state["step"]
                if step == 1:
                    tc = {"index": 0, "id": "call_obs", "type": "function", "function": {"name": "read_observation", "arguments": json.dumps({"body": "left"})}}
                    finish = "tool_calls"
                elif step == 2:
                    tc = {
                        "index": 0,
                        "id": "call_preview",
                        "type": "function",
                        "function": {
                            "name": "preview_grasp",
                            "arguments": json.dumps({
                                "body": "left",
                                "image": "robot/left/obs/0/cam_head.jpg",
                                "pose": pose,
                                "gripper": 1.0,
                            }),
                        },
                    }
                    finish = "tool_calls"
                elif step == 3:
                    # Capture the image data URL sent back to the model after preview_grasp!
                    for msg in messages:
                        if msg.get("role") == "tool" and msg.get("tool_call_id") == "call_preview":
                            state["preview_payload"] = msg.get("content")
                        content = msg.get("content")
                        if isinstance(content, list):
                            for part in content:
                                if isinstance(part, dict) and part.get("type") == "image_url":
                                    state["preview_images_seen"].append(part["image_url"]["url"])
                    tc = {
                        "index": 0,
                        "id": "call_finish",
                        "type": "function",
                        "function": {
                            "name": "finish",
                            "arguments": json.dumps({"outcome": "success", "reason": "grasp preview confirmed on_surface"}),
                        },
                    }
                    finish = "tool_calls"
                else:
                    tc = None
                    finish = "stop"

                if tc is not None:
                    chunks = [
                        {"id": f"chatcmpl-{step}", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [tc]}, "finish_reason": None}]},
                        {"id": f"chatcmpl-{step}", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {}, "finish_reason": finish}], "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}},
                    ]
                else:
                    chunks = [
                        {"id": f"chatcmpl-{step}", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Done."}, "finish_reason": None}]},
                        {"id": f"chatcmpl-{step}", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 20, "completion_tokens": 2, "total_tokens": 22}},
                    ]

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            for chunk in chunks:
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode("utf-8"))
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, state


def test_robot_agent_end_to_end_with_preview_grasp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("no_proxy", "localhost,127.0.0.1")
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")

    # Compute the pose from a temporary snapshot first so the mock server knows the exact pose.
    probe_dir = tmp_path / "probe"
    scene = _render_tabletop_snapshot(probe_dir, tick=0, with_depth=True)
    pose = _top_down_rim_pose(scene["bowl_center"] + np.array([-0.068, 0.0, scene["bowl_h"]]), scene["bowl_center"])

    server, state = _start_mock_openai_server(pose)
    port = server.server_address[1]
    try:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        config = WorkspaceConfig(
            providers=ProvidersConfig(
                openai=OpenAIProviderConfig(base_url=f"http://127.0.0.1:{port}/v1", api_key="test-key")
            ),
            model=ModelConfig(
                provider="openai",
                api_mode="chat_completions",
                name="mock-model",
                limit=ModelLimit(context=128000, output=16384),
            ),
            agent=AgentConfig(permission_mode="full"),
            runtime=RuntimeConfig(),
        )
        config._workspace = workspace

        async def run_flow() -> tuple[str, str | None, Path]:
            app = await Application.create(workspace, config=config, check_model=False, new_session=True)
            try:
                assert app.session_dir is not None
                assert app.runtime is not None
                _render_tabletop_snapshot(app.session_dir, tick=0, with_depth=True)
                run = await app.runtime.start_run(Graph())
                await app.runtime.apply_patch(
                    run.run_id,
                    GraphPatch.add_node(
                        "grasp_step",
                        "robot_agent",
                        description="preview grasp on the bowl rim",
                        params={"task": "Use body left and verify the grasp pose with preview_grasp."},
                    ),
                )
                for _ in range(200):
                    status = await app.runtime.status(run.run_id)
                    node_state = next(n for n in status.nodes if n.node_id == "grasp_step")
                    if node_state.state in ("finished", "failed", "stopped"):
                        return node_state.state, node_state.outcome, app.session_dir
                    await asyncio.sleep(0.05)
                raise AssertionError("robot_agent node did not finish in time")
            finally:
                await app.aclose()

        node_state, outcome, session_dir = asyncio.run(run_flow())
        assert node_state == "finished"
        assert outcome == "success"
        assert len(state["preview_images_seen"]) >= 1
        preview_files = list((session_dir / "images" / "grasp_step").glob("*.png"))
        assert len(preview_files) == 1
        with Image.open(preview_files[0]) as im:
            assert im.size[0] == 3 * 640 + 2 * 8
    finally:
        server.shutdown()
        server.server_close()
