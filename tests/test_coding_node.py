"""Unit, integration and end-to-end tests for the `coding` node and `robot_agent` program execution.

Exercises the complete code-as-policy workflow without requiring Isaac Sim or external LLM keys:
1. Versioned program storage (`programs/<name>/v<N>.py`) and metadata catalog.
2. Static AST checks (syntax, allowed imports, `async def run(robot, ...)`, awaited `send_action`, warnings).
3. Snapshot dry runs (`DryRunRobot`): kinematic simulation across `move_ee`, ego actions and `set_gripper`,
   depth-grounded grasp contact checks, error validation, and RGB-D 3D gripper ghost preview rendering.
4. Delivery quality gate (`deliver_program` refuses untested or failed dry runs).
5. Live execution (`execute_program` / `run_program`) against a real `run_simulation` loop, including
   cooperative `StopRequested` cancellation and compaction `old_result` preservation.
6. Multi-process end-to-end run (`Application` + `RuntimeService` + `RobotAgentNode` + `CodingNode` +
   local fake streaming OpenAI server + real `run_simulation`):
     request -> static check error self-correction -> v1 dry run & preview delivery -> real v1 grasp miss
     -> failure report sent back to coding -> persistent conversation iterates to v2 -> v2 dry run & preview
     -> real v2 pick & lift succeeds -> peer shutdown -> cross-stage program reuse in the same conversation.
"""

from __future__ import annotations

import asyncio
import http.server
import json
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest
import trimesh
from PIL import Image

from emerge.agent.state import TurnContext
from emerge.application import Application
from emerge.config import (
    AgentConfig,
    ModelConfig,
    ModelLimit,
    ModelOptions,
    OpenAIProviderConfig,
    ProvidersConfig,
    RuntimeConfig,
    WorkspaceConfig,
)
from emerge.exceptions import StopRequested
from emerge.graph.builder import GraphBuilder
from emerge.graph.edge import StartEdge, StartSource
from emerge.graph.messages import Ref
from emerge.nodes import NODE_TYPES, CodingNode
from emerge.nodes.coding.preview import render_dry_run_preview
from emerge.nodes.coding.programs import (
    check_program,
    dry_run_program,
    execute_program,
    list_program_names,
    list_program_versions,
    program_catalog,
    read_program_record,
    record_dry_run,
    save_program,
)
from emerge.nodes.coding.tools import (
    CodingAgentDeps,
    deliver_program,
    dry_run_program as dry_run_tool,
    list_programs as list_programs_tool,
    read_program as read_program_tool,
    write_program as write_program_tool,
)
from emerge.nodes.deps import NodeAgentDeps
from emerge.nodes.robot_agent.tools.programs import run_program as run_program_tool
from robot.base.client.robot_client import RobotClient
from robot.base.protocol.frames import matrix_pose, pose_matrix
from robot.base.protocol.manifest import Body, Manifest
from robot.base.protocol.paths import action_path
from robot.base.protocol.snapshots import EndReason
from robot.base.simulation.driver import ActionSpec, GripperPart, RobotDriver
from robot.base.simulation.loop import run_simulation

# Downward-facing end-effector orientation: +x down (0, 0, -1), +y left (0, 1, 0), +z forward (1, 0, 0).
DOWN_QUAT = matrix_pose(
    np.array([
        [0.0, 0.0, 1.0, 0.0],
        [0.0, 1.0, 0.0, 0.0],
        [-1.0, 0.0, 0.0, 0.0],
        [0.0, 0.0, 0.0, 1.0],
    ])
)[3:]


# -- synthetic 3D tabletop robot driver ----------------------------------------------------


def _make_gripper_meshes(folder: Path) -> list[GripperPart]:
    """Create simple parallel-jaw gripper STL meshes matching an X5-like end effector."""
    folder.mkdir(parents=True, exist_ok=True)
    palm_path = folder / "palm.stl"
    left_path = folder / "left_finger.stl"
    right_path = folder / "right_finger.stl"
    # End effector origin is between the fingertips; palm sits behind it along -x.
    trimesh.creation.box(extents=(0.045, 0.068, 0.032)).export(palm_path)
    trimesh.creation.box(extents=(0.068, 0.010, 0.016)).export(left_path)
    trimesh.creation.box(extents=(0.068, 0.010, 0.016)).export(right_path)
    return [
        GripperPart(mesh=palm_path, pose=(-0.072, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0), opening=(0.0, 0.0, 0.0)),
        GripperPart(mesh=left_path, pose=(-0.018, 0.005, 0.0, 1.0, 0.0, 0.0, 0.0), opening=(0.0, 0.044, 0.0)),
        GripperPart(mesh=right_path, pose=(-0.018, -0.005, 0.0, 1.0, 0.0, 0.0, 0.0), opening=(0.0, -0.044, 0.0)),
    ]


def _look_at_extrinsics(eye: np.ndarray, target: np.ndarray, world_up: np.ndarray) -> np.ndarray:
    """Camera-to-world 4x4 matrix in OpenCV's optical frame (+x right, +y down, +z forward)."""
    forward = target - eye
    forward = forward / np.linalg.norm(forward)
    right = np.cross(forward, world_up)
    right = right / np.linalg.norm(right)
    down = np.cross(forward, right)
    mat = np.eye(4)
    mat[:3, 0] = right
    mat[:3, 1] = down
    mat[:3, 2] = forward
    mat[:3, 3] = eye
    return mat


class TabletopFakeDriver(RobotDriver):
    """Lightweight 3D RGB-D tabletop simulator implementing `RobotDriver` for deterministic testing.

    Simulates a single-body `left` arm (`left_arm`) with two cameras (`cam_head` fixed overview and
    `cam_left_wrist` mounted on `left_arm`), parallel-jaw gripper meshes, a graspable cylindrical bottle
    and a blue placement bowl. Closing the gripper within tolerance of the bottle attaches it and reports
    gripper reading 0.54; closing outside tolerance reports 0.19 (closed on nothing).
    """

    def __init__(self, mesh_dir: Path, *, width: int = 320, height: int = 240) -> None:
        self._mesh_dir = mesh_dir
        self._width = width
        self._height = height
        self._gripper_parts: list[GripperPart] = []
        self._stop = threading.Event()
        self._steps = 0
        self._joints = [0.0] * 6
        self._ee_pose = [0.26, 0.10, 0.24, *DOWN_QUAT]
        self._gripper = 1.0
        # Target cylindrical bottle resting on the table (z = 0..0.11 m).
        self.bottle_pos = np.array([0.36, 0.04, 0.055], dtype=float)
        self.bottle_radius = 0.024
        self.bottle_height = 0.11
        self.bottle_grasped = False
        self._grasp_offset = np.zeros(3, dtype=float)
        # Secondary landmark bowl on the table.
        self.bowl_pos = np.array([0.36, -0.14, 0.025], dtype=float)
        self.bowl_radius = 0.055
        self._intrinsics = np.array(
            [
                [310.0, 0.0, width / 2.0],
                [0.0, 310.0, height / 2.0],
                [0.0, 0.0, 1.0],
            ],
            dtype=np.float64,
        )
        self._head_extrinsics = _look_at_extrinsics(
            eye=np.array([0.04, -0.02, 0.50]),
            target=np.array([0.36, 0.00, 0.06]),
            world_up=np.array([0.0, 0.0, 1.0]),
        )
        self._images: dict[str, np.ndarray] = {}
        self._depths: dict[str, np.ndarray] = {}
        self._dirty = True
        self._delay_sec = 0.0

    def request_finish(self) -> None:
        self._stop.set()

    def set_step_delay(self, seconds: float) -> None:
        self._delay_sec = seconds

    def arms(self) -> dict[str, str]:
        return {
            "left_arm": (
                "Simulated ARX X5 arm: 6 joints, parallel gripper opening up to 8.8 cm. "
                "Closed on nothing reads ~0.19; closed on an object reads > 0.25."
            )
        }

    def cameras(self) -> dict[str, str]:
        return {
            "cam_head": "fixed, above and behind the table",
            "cam_left_wrist": "on the wrist of left_arm, above its gripper looking along the fingers",
        }

    def actions(self) -> dict[str, ActionSpec]:
        return {
            "move_ee": ActionSpec(
                "pose: [x, y, z, qw, qx, qy, qz] in the body's frame, metres; gripper: optional 0..1.",
                poses=("pose",),
            ),
            "set_gripper": ActionSpec("gripper: 0..1, 1 fully open, 0 closed."),
            "ego_move_forward": ActionSpec("cm: positive distance along +x of the gripper."),
            "ego_move_backward": ActionSpec("cm: positive distance along -x of the gripper."),
            "ego_move_left": ActionSpec("cm: positive distance along +y of the gripper."),
            "ego_move_right": ActionSpec("cm: positive distance along -y of the gripper."),
            "ego_move_up": ActionSpec("cm: positive distance along +z of the gripper."),
            "ego_move_down": ActionSpec("cm: positive distance along -z of the gripper."),
            "go_home": ActionSpec("open_gripper: bool, optional, defaults to true."),
            "stay": ActionSpec("steps: integer >= 1."),
        }

    def gripper(self, arm: str) -> list[GripperPart]:
        return list(self._gripper_parts) if arm == "left_arm" else []

    def manifest(self) -> Manifest:
        return Manifest(
            bodies={
                "left": Body(
                    name="left",
                    base_pose=None,
                    arms=("left_arm",),
                    cameras=("cam_head", "cam_left_wrist"),
                    allowed_actions=tuple(self.actions().keys()),
                )
            }
        )

    def tick_seconds(self) -> float:
        return 0.04

    def get_joint_positions(self, arm: str) -> list[float]:
        return list(self._joints)

    def get_ee_pose(self, arm: str) -> list[float]:
        return list(self._ee_pose)

    def get_gripper(self, arm: str) -> float:
        return float(self._gripper)

    def get_images(self) -> dict[str, np.ndarray]:
        self._render_if_needed()
        return {k: v.copy() for k, v in self._images.items()}

    def get_depths(self) -> dict[str, np.ndarray]:
        self._render_if_needed()
        return {k: v.copy() for k, v in self._depths.items()}

    def get_intrinsics(self, camera: str) -> np.ndarray:
        return self._intrinsics.copy()

    def get_extrinsics(self, camera: str) -> np.ndarray:
        if camera == "cam_head":
            return self._head_extrinsics.copy()
        # Wrist camera sits 10 cm behind and 6 cm above (+z) the grasp point, tilted slightly toward it.
        ee = pose_matrix(self._ee_pose)
        eye = ee[:3, 3] - 0.14 * ee[:3, 0] + 0.06 * ee[:3, 2]
        target = ee[:3, 3] + 0.12 * ee[:3, 0]
        return _look_at_extrinsics(eye, target, ee[:3, 2])

    def get_score(self) -> float:
        return 100.0 if self.is_success() else 0.0

    def is_success(self) -> bool:
        return bool(self.bottle_grasped and self.bottle_pos[2] >= 0.14)

    def get_steps(self) -> int:
        return self._steps

    def get_step_limit(self) -> int | None:
        return 400

    def get_end_reason(self) -> EndReason | None:
        return None

    def execute_action(self, actions: dict[str, dict[str, Any]]) -> dict[str, str]:
        if self._delay_sec > 0:
            time.sleep(self._delay_sec)
        self._steps += 1
        results: dict[str, str] = {}
        for arm, spec in actions.items():
            atype = spec["action_type"]
            params = spec.get("parameters") or {}
            if atype == "move_ee":
                pose = [float(x) for x in params["pose"]]
                if pose[2] < -0.02:
                    results[arm] = "Failed: pose would hit the table."
                    continue
                self._ee_pose = pose
                if self.bottle_grasped:
                    self.bottle_pos = np.asarray(self._ee_pose[:3]) + self._grasp_offset
                if "gripper" in params and params["gripper"] is not None:
                    self._apply_gripper(float(params["gripper"]))
                results[arm] = f"Moved {arm} to {np.round(pose[:3], 3).tolist()}."
            elif atype == "set_gripper":
                self._apply_gripper(float(params["gripper"]))
                results[arm] = f"Set {arm} gripper; reading {self._gripper:.3f}."
            elif atype.startswith("ego_move_"):
                cm = float(params["cm"])
                axis_map = {
                    "ego_move_forward": (0, 1),
                    "ego_move_backward": (0, -1),
                    "ego_move_left": (1, 1),
                    "ego_move_right": (1, -1),
                    "ego_move_up": (2, 1),
                    "ego_move_down": (2, -1),
                }
                axis, sign = axis_map[atype]
                frame = pose_matrix(self._ee_pose)
                delta = np.zeros(3)
                delta[axis] = sign * (cm / 100.0)
                frame[:3, 3] = frame[:3, 3] + frame[:3, :3] @ delta
                if frame[2, 3] < -0.02:
                    results[arm] = "Failed: ego move would hit the table."
                    continue
                self._ee_pose = matrix_pose(frame)
                if self.bottle_grasped:
                    self.bottle_pos = np.asarray(self._ee_pose[:3]) + self._grasp_offset
                results[arm] = f"Executed {atype} ({cm} cm)."
            elif atype == "go_home":
                self._ee_pose = [0.26, 0.10, 0.24, *DOWN_QUAT]
                if params.get("open_gripper", True):
                    self._apply_gripper(1.0)
                results[arm] = f"{arm} returned home."
            elif atype == "stay":
                results[arm] = f"{arm} stayed."
            else:
                results[arm] = f"Failed: unknown action {atype!r}."
        self._dirty = True
        return results

    def _apply_gripper(self, requested: float) -> None:
        if requested >= 0.45:
            self._gripper = requested
            if self.bottle_grasped:
                self.bottle_grasped = False
                self.bottle_pos[2] = self.bottle_height / 2.0
            return
        # Check whether the end effector aligns with the bottle body (xy within 2.5 cm, z within [0.015, 0.088] m).
        ee = np.asarray(self._ee_pose[:3], dtype=float)
        xy_err = float(np.linalg.norm(ee[:2] - self.bottle_pos[:2]))
        z_low = self.bottle_pos[2] - self.bottle_height / 2.0 + 0.010
        z_high = self.bottle_pos[2] + self.bottle_height / 2.0 - 0.018
        if xy_err <= 0.025 and z_low <= ee[2] <= z_high:
            self.bottle_grasped = True
            self._grasp_offset = self.bottle_pos - ee
            self._gripper = 0.54
        else:
            self.bottle_grasped = False
            self._gripper = 0.19

    def save_scene(self, path: Path) -> None:
        path.write_text(json.dumps({"ee_pose": self._ee_pose, "bottle": self.bottle_pos.tolist()}), encoding="utf-8")

    def load_scene(self, path: Path) -> None:
        pass

    def start(self) -> None:
        self._gripper_parts = _make_gripper_meshes(self._mesh_dir)
        self._dirty = True

    def close(self) -> None:
        self._stop.set()

    def is_finished(self) -> bool:
        return self._stop.is_set()

    def bottle_pixel(self, camera: str = "cam_head", *, z_offset: float = 0.0) -> list[float]:
        """Exact projected pixel [u, v] of the bottle center (plus optional z offset) in `camera`."""
        to_cam = np.linalg.inv(self.get_extrinsics(camera))
        pt = self.bottle_pos + np.array([0.0, 0.0, z_offset])
        cam_pt = to_cam[:3, :3] @ pt + to_cam[:3, 3]
        u = float(self._intrinsics[0, 0] * cam_pt[0] / cam_pt[2] + self._intrinsics[0, 2])
        v = float(self._intrinsics[1, 1] * cam_pt[1] / cam_pt[2] + self._intrinsics[1, 2])
        return [round(u, 1), round(v, 1)]

    def _render_if_needed(self) -> None:
        if not self._dirty:
            return
        for cam in ("cam_head", "cam_left_wrist"):
            rgb, depth = self._render_camera(self.get_extrinsics(cam))
            self._images[cam] = rgb
            self._depths[cam] = depth
        self._dirty = False

    def _render_camera(self, extrinsics: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Ray-cast a crisp tabletop scene (table, bottle cylinder, blue bowl) producing exact RGB + depth."""
        h, w = self._height, self._width
        fx, fy = self._intrinsics[0, 0], self._intrinsics[1, 1]
        cx, cy = self._intrinsics[0, 2], self._intrinsics[1, 2]
        cols, rows = np.meshgrid(np.arange(w, dtype=np.float64), np.arange(h, dtype=np.float64))
        ray_cam = np.stack(((cols - cx) / fx, (rows - cy) / fy, np.ones_like(cols)), axis=-1)
        rot = extrinsics[:3, :3]
        origin = extrinsics[:3, 3]
        ray_dir = ray_cam @ rot.T

        rgb = np.full((h, w, 3), (36, 40, 48), dtype=np.uint8)
        depth = np.full((h, w), np.nan, dtype=np.float32)

        # 1. Table plane z = 0.0 within workspace bounds.
        with np.errstate(divide="ignore", invalid="ignore"):
            t_table = (0.0 - origin[2]) / ray_dir[..., 2]
        hit_table = (ray_dir[..., 2] < -1e-4) & (t_table > 0.05) & (t_table < 2.0)
        px = origin[0] + t_table * ray_dir[..., 0]
        py = origin[1] + t_table * ray_dir[..., 1]
        in_table = hit_table & (px >= 0.08) & (px <= 0.68) & (py >= -0.35) & (py <= 0.35)
        checker = ((np.floor(px * 12).astype(int) + np.floor(py * 12).astype(int)) & 1) == 0
        rgb[in_table & checker] = (205, 200, 190)
        rgb[in_table & ~checker] = (188, 182, 172)
        depth[in_table] = t_table[in_table].astype(np.float32)

        # 2. Blue placement bowl (short cylinder on table).
        self._raycast_cylinder(
            rgb,
            depth,
            origin,
            ray_dir,
            center=self.bowl_pos,
            radius=self.bowl_radius,
            height=0.05,
            side_color=(52, 118, 212),
            top_color=(82, 152, 238),
        )

        # 3. Target crimson-white bottle cylinder.
        self._raycast_cylinder(
            rgb,
            depth,
            origin,
            ray_dir,
            center=self.bottle_pos,
            radius=self.bottle_radius,
            height=self.bottle_height,
            side_color=(214, 58, 66),
            top_color=(244, 240, 236),
        )

        # 4. Draw simple live gripper marker in cam_head so movement is visible across snapshots.
        to_cam = np.linalg.inv(extrinsics)
        ee_cam = to_cam[:3, :3] @ np.asarray(self._ee_pose[:3]) + to_cam[:3, 3]
        if ee_cam[2] > 0.08:
            u = int(round(fx * ee_cam[0] / ee_cam[2] + cx))
            v = int(round(fy * ee_cam[1] / ee_cam[2] + cy))
            if 0 <= u < w and 0 <= v < h:
                cv2.circle(rgb, (u, v), 5, (30, 35, 45), -1, cv2.LINE_AA)
                cv2.circle(rgb, (u, v), 3, (80, 235, 255), -1, cv2.LINE_AA)
        return rgb, depth

    def _raycast_cylinder(
        self,
        rgb: np.ndarray,
        depth: np.ndarray,
        origin: np.ndarray,
        ray_dir: np.ndarray,
        *,
        center: np.ndarray,
        radius: float,
        height: float,
        side_color: tuple[int, int, int],
        top_color: tuple[int, int, int],
    ) -> None:
        z_min = center[2] - height / 2.0
        z_max = center[2] + height / 2.0
        ox, oy = origin[0] - center[0], origin[1] - center[1]
        dx, dy = ray_dir[..., 0], ray_dir[..., 1]

        # Side intersection.
        a = dx * dx + dy * dy
        b = 2.0 * (ox * dx + oy * dy)
        c = ox * ox + oy * oy - radius * radius
        disc = b * b - 4.0 * a * c
        valid_disc = (disc >= 0.0) & (a > 1e-10)
        sqrt_disc = np.sqrt(np.maximum(disc, 0.0))
        t_side = np.where(valid_disc, (-b - sqrt_disc) / np.where(valid_disc, 2.0 * a, 1.0), np.inf)
        z_side = origin[2] + t_side * ray_dir[..., 2]
        hit_side = valid_disc & (t_side > 0.04) & (z_side >= z_min) & (z_side <= z_max)
        nearer_side = hit_side & (~np.isfinite(depth) | (t_side < depth))
        if nearer_side.any():
            # Simple directional Lambertian shading on the cylinder side.
            hx = ox + t_side[nearer_side] * dx[nearer_side]
            hy = oy + t_side[nearer_side] * dy[nearer_side]
            shade = np.clip(0.58 + 0.42 * ((-0.6 * hx + 0.8 * hy) / radius), 0.35, 1.15)
            shaded = np.clip(np.outer(shade, np.asarray(side_color, dtype=np.float64)), 0, 255).astype(np.uint8)
            rgb[nearer_side] = shaded
            depth[nearer_side] = t_side[nearer_side].astype(np.float32)

        # Top cap intersection.
        with np.errstate(divide="ignore", invalid="ignore"):
            t_top = (z_max - origin[2]) / ray_dir[..., 2]
        hit_top = (ray_dir[..., 2] < -1e-4) & (t_top > 0.04)
        tx = ox + t_top * dx
        ty = oy + t_top * dy
        in_cap = hit_top & (tx * tx + ty * ty <= radius * radius)
        nearer_cap = in_cap & (~np.isfinite(depth) | (t_top < depth))
        if nearer_cap.any():
            rgb[nearer_cap] = top_color
            depth[nearer_cap] = t_top[nearer_cap].astype(np.float32)


def _start_sim_thread(driver: TabletopFakeDriver, session_dir: Path) -> threading.Thread:
    thread = threading.Thread(
        target=run_simulation,
        args=(driver, session_dir),
        kwargs={"poll_interval": 0.01, "save_scene": False, "record": False},
        daemon=True,
    )
    thread.start()
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        try:
            client = RobotClient(session_dir, "left")
            if client.read_state() is not None and client.read_observation() is not None:
                return thread
        except Exception:
            pass
        time.sleep(0.02)
    raise TimeoutError("fake simulation did not publish initial snapshot within 10 s")


# -- scripted fake OpenAI streaming server for multi-process E2E ---------------------------


class _ScriptedOpenAIServer:
    """Minimal local OpenAI `chat/completions` streaming server routing scripted turns by agent role."""

    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._httpd: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""

    def start(self) -> str:
        parent = self

        class RequestHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                pass

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                with parent._lock:
                    parent.calls.append(payload)
                    reply = parent._handler(payload)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                chunks = _sse_chunks(reply)
                for chunk in chunks:
                    self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RequestHandler)
        port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}/v1"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self.base_url

    def close(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None


def _sse_chunks(reply: dict[str, Any]) -> list[dict[str, Any]]:
    """Build valid OpenAI chat.completion.chunk payloads for text and/or tool calls."""
    cid = f"chatcmpl-{int(time.time() * 1000)}"
    chunks: list[dict[str, Any]] = []
    text = reply.get("text")
    tool_calls = reply.get("tool_calls") or []
    if text:
        chunks.append({
            "id": cid,
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": "fake-coding-model",
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}],
        })
    for idx, call in enumerate(tool_calls):
        chunks.append({
            "id": cid,
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": "fake-coding-model",
            "choices": [{
                "index": 0,
                "delta": {
                    "role": "assistant",
                    "tool_calls": [{
                        "index": idx,
                        "id": call["id"],
                        "type": "function",
                        "function": {
                            "name": call["name"],
                            "arguments": json.dumps(call["arguments"], ensure_ascii=False),
                        },
                    }],
                },
                "finish_reason": None,
            }],
        })
    finish_reason = "tool_calls" if tool_calls else "stop"
    chunks.append({
        "id": cid,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": "fake-coding-model",
        "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
        "usage": {"prompt_tokens": 120, "completion_tokens": 45, "total_tokens": 165},
    })
    return chunks


# -- reusable robot program sources for tests ----------------------------------------------

PICK_BOTTLE_V1_SHALLOW = """\
async def run(
    robot,
    body: str = "left",
    arm: str = "left_arm",
    camera: str = "cam_head",
    target_pixel: list[float] | None = None,
    z_offset: float = 0.045,
    lift_cm: float = 12.0,
):
    obs = robot.read_observation(body)
    image = obs["cameras"][camera]["image"]
    robot.pick_image(image)
    located = robot.locate_pixels(body, image, [target_pixel])
    point = located["points"][0]["point"]
    if point is None:
        return ProgramResult(ok=False, reason="depth returned null at target pixel")

    rot = np.array([[0.0, 0.0, 1.0], [0.0, 1.0, 0.0], [-1.0, 0.0, 0.0]])
    grasp_m = np.eye(4)
    grasp_m[:3, :3] = rot
    grasp_m[:3, 3] = [point[0], point[1], point[2] + z_offset]
    grasp_pose = matrix_pose(grasp_m)

    pregrasp_m = grasp_m.copy()
    pregrasp_m[:3, 3] -= 0.08 * grasp_m[:3, 0]
    pregrasp_pose = matrix_pose(pregrasp_m)

    r1 = await robot.send_action(body, {arm: {"action_type": "move_ee", "parameters": {"pose": pregrasp_pose, "gripper": 1.0}}})
    if r1["actions"][arm]["status"] != "completed":
        return ProgramResult(ok=False, reason=f"pregrasp failed: {r1['actions'][arm]['result']}")

    r2 = await robot.send_action(body, {arm: {"action_type": "move_ee", "parameters": {"pose": grasp_pose}}})
    if r2["actions"][arm]["status"] != "completed":
        return ProgramResult(ok=False, reason=f"grasp approach failed: {r2['actions'][arm]['result']}")

    r3 = await robot.send_action(body, {arm: {"action_type": "set_gripper", "parameters": {"gripper": 0.0}}})
    gripper_after = r3["arms"][arm]["gripper"]
    robot.log(f"closed gripper reading={gripper_after:.3f} at z={grasp_pose[2]:.3f}")
    if gripper_after <= 0.25:
        robot.pick_image(r3["cameras"][camera]["image"])
        return ProgramResult(
            ok=False,
            reason=f"grasp check failed: gripper closed on nothing ({gripper_after:.3f} <= 0.25)",
            metrics={"gripper_after": gripper_after, "grasp_z": grasp_pose[2]},
        )

    r4 = await robot.send_action(body, {arm: {"action_type": "ego_move_backward", "parameters": {"cm": lift_cm}}})
    final_pose = r4["arms"][arm]["ee_pose"]
    final_gripper = r4["arms"][arm]["gripper"]
    robot.pick_image(r4["cameras"][camera]["image"])
    return ProgramResult(
        ok=final_gripper > 0.25,
        reason=f"picked bottle and lifted {lift_cm:.1f} cm (gripper={final_gripper:.3f})",
        metrics={"gripper_after": final_gripper, "final_z": final_pose[2], "lift_cm": lift_cm},
    )
"""

PICK_BOTTLE_V2_FIXED = PICK_BOTTLE_V1_SHALLOW.replace("z_offset: float = 0.045,", "z_offset: float = -0.025,")


# -- fake NodeContext for unit/integration tests -------------------------------------------


class _FakeNodeContext:
    def __init__(self, session_dir: Path, run_id: str = "run1", node_id: str = "operator") -> None:
        self.node_id = node_id
        self.instance_id = f"{node_id}@v0"
        self.run_id = run_id
        self.session_dir = session_dir
        self.artifacts_dir = session_dir / "runs" / run_id / "nodes" / node_id / self.instance_id
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self.instance_description = "test node"
        self.outcomes = ("done",)
        self.sent_messages: list[dict[str, Any]] = []
        self.allow_run = True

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

    async def send_message(self, to: str, *, text: str | None = None, data: Any = None, refs: Any = ()) -> Any:
        self.sent_messages.append({"to": to, "text": text, "data": data, "refs": list(refs)})
        return None

    async def wait_for_run_permission(self) -> bool:
        return self.allow_run


# -- tests ---------------------------------------------------------------------------------


def test_coding_node_registered_in_builtin_types() -> None:
    assert CodingNode in NODE_TYPES
    assert CodingNode.name == "coding"
    assert CodingNode.acts_on_environment is False
    assert CodingNode.outcomes == ("done",)
    assert CodingNode.Request is not None


def test_static_program_checker() -> None:
    good = check_program(PICK_BOTTLE_V2_FIXED)
    assert good.ok is True
    assert good.errors == []
    param_names = [p.name for p in good.params]
    assert param_names == ["body", "arm", "camera", "target_pixel", "z_offset", "lift_cm"]
    assert good.params[4].default == -0.025

    # Syntax error.
    bad_syntax = check_program("async def run(robot:\n    pass\n")
    assert not bad_syntax.ok
    assert any("syntax error" in err for err in bad_syntax.errors)

    # Sync def instead of async def.
    sync_run = check_program("def run(robot, body='left'):\n    return ProgramResult(ok=True)\n")
    assert not sync_run.ok
    assert any("async def run" in err for err in sync_run.errors)

    # Unawaited robot.send_action call.
    no_await = check_program(
        "async def run(robot, body='left'):\n"
        "    robot.send_action(body, {'left_arm': {'action_type': 'stay'}})\n"
        "    return ProgramResult(ok=True)\n"
    )
    assert not no_await.ok
    assert any("must be awaited" in err for err in no_await.errors)

    # Forbidden imports and built-ins.
    forbidden = check_program(
        "import openai\nimport subprocess\n"
        "async def run(robot):\n"
        "    open('/etc/passwd')\n"
        "    return ProgramResult(ok=True)\n"
    )
    assert not forbidden.ok
    assert len(forbidden.errors) >= 3

    # Missing robot first parameter & *args.
    bad_sig = check_program("async def run(body, *args):\n    return ProgramResult(ok=True)\n")
    assert not bad_sig.ok
    assert any("first parameter" in err for err in bad_sig.errors)
    assert any("*args" in err for err in bad_sig.errors)

    # Non-blocking warnings: no feedback check and no return.
    warn_only = check_program(
        "async def run(robot, body='left'):\n"
        "    await robot.send_action(body, {'left_arm': {'action_type': 'stay'}})\n"
    )
    assert warn_only.ok is True
    assert any("no return value" in w for w in warn_only.warnings)
    assert any("without inspecting" in w for w in warn_only.warnings)


def test_program_storage_and_versioning(tmp_path: Path) -> None:
    session_dir = tmp_path / "session"
    session_dir.mkdir()

    meta1, _, path1 = save_program(session_dir, "pick_bottle", PICK_BOTTLE_V1_SHALLOW, "initial shallow pick")
    meta2, _, path2 = save_program(session_dir, "pick_bottle", PICK_BOTTLE_V2_FIXED, "lowered grasp offset")
    assert meta1.version == 1
    assert meta2.version == 2
    assert path1.name == "v1.py" and path2.name == "v2.py"
    assert list_program_names(session_dir) == ["pick_bottle"]
    assert list_program_versions(session_dir, "pick_bottle") == [1, 2]

    latest_meta, latest_src, _ = read_program_record(session_dir, "pick_bottle")
    assert latest_meta.version == 2
    assert "z_offset: float = -0.025" in latest_src

    v1_meta, v1_src, _ = read_program_record(session_dir, "pick_bottle", 1)
    assert v1_meta.version == 1
    assert "z_offset: float = 0.045" in v1_src

    catalog = program_catalog(session_dir)
    assert len(catalog) == 1
    assert catalog[0]["latest_version"] == 2

    with pytest.raises(ValueError):
        save_program(session_dir, "Bad-Name", PICK_BOTTLE_V2_FIXED, "invalid name")
    with pytest.raises(FileNotFoundError):
        read_program_record(session_dir, "pick_bottle", 99)


def test_dry_run_depth_contact_preview_and_delivery_gate(tmp_path: Path) -> None:
    session_dir = tmp_path / "session"
    driver = TabletopFakeDriver(tmp_path / "meshes")
    sim_thread = _start_sim_thread(driver, session_dir)
    try:
        action_before = action_path(session_dir / "robot" / "left").read_text(encoding="utf-8")
        bottle_uv = driver.bottle_pixel("cam_head", z_offset=0.02)

        # Save v1 (too high -> misses bottle depth points during dry run) and v2 (lands right on bottle).
        save_program(session_dir, "pick_bottle", PICK_BOTTLE_V1_SHALLOW, "too high z_offset")
        save_program(session_dir, "pick_bottle", PICK_BOTTLE_V2_FIXED, "aligned on bottle body")

        # 1. Dry-run v1: depth contact check detects 0 points between fingers -> program aborts cleanly.
        report_v1 = asyncio.run(
            dry_run_program(
                session_dir,
                "pick_bottle",
                1,
                body="left",
                arm="left_arm",
                params={"target_pixel": bottle_uv},
            )
        )
        assert report_v1.ok is False
        assert "closed on nothing" in report_v1.reason
        assert len(report_v1.planned_actions) == 3
        assert report_v1.planned_actions[2].contact_points == 0
        record_dry_run(session_dir, report_v1)

        # 2. Dry-run v2: depth contact detects bottle points -> full 4-step chain passes!
        report_v2 = asyncio.run(
            dry_run_program(
                session_dir,
                "pick_bottle",
                2,
                body="left",
                arm="left_arm",
                params={"target_pixel": bottle_uv},
            )
        )
        assert report_v2.ok is True, report_v2.reason
        assert len(report_v2.planned_actions) == 4
        assert (report_v2.planned_actions[2].contact_points or 0) >= 3
        assert report_v2.final_gripper is not None and report_v2.final_gripper > 0.25

        # Dry run must never touch action.json!
        assert action_path(session_dir / "robot" / "left").read_text(encoding="utf-8") == action_before

        # 3. Render visual preview with 3D gripper ghost & trajectory arrows.
        preview = render_dry_run_preview(session_dir, report_v2)
        assert preview is not None
        assert preview.width >= 640 and preview.height >= 280
        preview_out = tmp_path / "preview_v2.png"
        preview.save(preview_out)
        assert Image.open(preview_out).size == preview.size

        # 4. Delivery gate via coding tools: v1 (failed dry run) must be refused; v2 succeeds after dry_run tool.
        fake_ctx = _FakeNodeContext(session_dir, node_id="coder")
        deps = CodingAgentDeps(node=fake_ctx, active_sender="operator", active_seq=7)  # type: ignore[arg-type]
        turn_ctx = TurnContext.create(session_dir, deps=deps, run_id="run1")

        # Also verify list_programs, read_program and write_program tool wrappers.
        listed = asyncio.run(list_programs_tool.invoke({}, turn_ctx))
        assert listed.is_error is False and "pick_bottle" in listed.content
        read_res = asyncio.run(read_program_tool.invoke({"name": "pick_bottle", "version": 2}, turn_ctx))
        assert read_res.is_error is False and "z_offset: float = -0.025" in read_res.content
        bad_write = asyncio.run(
            write_program_tool.invoke({"name": "bad_prog", "source": "def run(robot): pass", "summary": "sync"}, turn_ctx)
        )
        assert bad_write.is_error is True and "async def run" in bad_write.content

        # Refuses failed v1.
        res_fail = asyncio.run(
            deliver_program.invoke({"name": "pick_bottle", "version": 1, "summary": "bad"}, turn_ctx)
        )
        assert res_fail.is_error is True
        assert "failed its last dry run" in res_fail.content

        # Refuses untested v2 before record_dry_run.
        res_untested = asyncio.run(
            deliver_program.invoke({"name": "pick_bottle", "version": 2, "summary": "untested"}, turn_ctx)
        )
        assert res_untested.is_error is True
        assert "has not been dry-run yet" in res_untested.content

        # Run dry_run_tool on v2 -> saves preview image and records passing dry run.
        dry_res = asyncio.run(
            dry_run_tool.invoke(
                {"name": "pick_bottle", "version": 2, "body": "left", "arm": "left_arm", "params": {"target_pixel": bottle_uv}},
                turn_ctx,
            )
        )
        assert dry_res.is_error is False
        assert len(dry_res.images) == 1

        # Deliver v2 -> succeeds and attaches preview Ref!
        del_res = asyncio.run(
            deliver_program.invoke({"name": "pick_bottle", "version": 2, "summary": "aligned pick"}, turn_ctx)
        )
        assert del_res.is_error is False
        assert deps.delivered is True
        assert len(fake_ctx.sent_messages) == 1
        sent = fake_ctx.sent_messages[0]
        assert sent["to"] == "operator"
        assert sent["data"]["program"] == "pick_bottle" and sent["data"]["version"] == 2
        assert len(sent["refs"]) == 1
        assert (fake_ctx.ref_dir(sent["refs"][0]) / "preview.png").is_file()
    finally:
        driver.request_finish()
        sim_thread.join(timeout=5.0)


def test_live_program_execution_and_stop_cancellation(tmp_path: Path) -> None:
    session_dir = tmp_path / "session"
    driver = TabletopFakeDriver(tmp_path / "meshes")
    sim_thread = _start_sim_thread(driver, session_dir)
    try:
        bottle_uv = driver.bottle_pixel("cam_head", z_offset=0.02)
        save_program(session_dir, "pick_bottle", PICK_BOTTLE_V2_FIXED, "aligned pick")

        fake_node = _FakeNodeContext(session_dir, run_id="run1", node_id="operator")
        RobotClient(session_dir, "left", run="run1", node="operator").hold("left_arm")

        # Missing version returns clean tool error.
        deps = NodeAgentDeps(node=fake_node)  # type: ignore[arg-type]
        turn_ctx = TurnContext.create(session_dir, deps=deps, run_id="run1")
        missing_res = asyncio.run(
            run_program_tool.invoke(
                {"program": "pick_bottle", "version": 2, "params": {"target_pixel": bottle_uv}},
                turn_ctx,
            )
        )
        assert missing_res.is_error is True
        assert "has no version v2" in missing_res.content

        # Execute saved version v1 via robot_agent's `run_program` tool.
        tool_res = asyncio.run(
            run_program_tool.invoke(
                {"program": "pick_bottle", "version": 1, "params": {"target_pixel": bottle_uv}},
                turn_ctx,
            )
        )
        assert tool_res.is_error is False, tool_res.content
        payload = json.loads(tool_res.content)
        assert payload["ok"] is True
        assert len(payload["steps"]) == 4
        assert payload["metrics"]["gripper_after"] > 0.4
        assert driver.is_success() is True
        assert len(tool_res.images) >= 1

        # Verify `old_result` compaction hook retains summary cleanly.
        assert run_program_tool.old_result is not None
        compacted = json.loads(run_program_tool.old_result({}, tool_res.content))
        assert compacted["program"] == "pick_bottle"
        assert compacted["ok"] is True
        assert compacted["step_count"] == 4

        # Verify immediate `StopRequested` propagation when stopped mid-execution.
        driver.set_step_delay(0.25)
        fake_node.allow_run = False
        with pytest.raises(StopRequested):
            asyncio.run(execute_program(fake_node, "pick_bottle", 1, params={"target_pixel": bottle_uv}))  # type: ignore[arg-type]
    finally:
        driver.request_finish()
        sim_thread.join(timeout=5.0)


def test_end_to_end_coding_workflow_with_iteration_and_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full multi-process E2E run:
    robot_agent -> coding (static check self-fix -> v1 dry run & preview -> deliver) ->
    robot_agent runs v1 -> real grasp miss -> feedback to coding -> coding iterates v2 ->
    robot_agent runs v2 -> real pick & lift succeeds -> coding ends -> second robot_agent reuses v2.
    """
    monkeypatch.setenv("no_proxy", "localhost,127.0.0.1")
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
    # Running the fake simulator in a thread under asyncio.run() cannot reinstall SIGINT handlers.
    monkeypatch.setattr("robot.base.simulation.loop._take_back_sigint", lambda: None)

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "AGENTS.md").write_text("# Test workspace\n", encoding="utf-8")
    (workspace / "USER.md").write_text("# Test user\n", encoding="utf-8")

    # Program v1: passes dry run when aiming at a slight offset or runs with real grasp miss.
    # To test BOTH dry-run success AND real-execution feedback iteration cleanly, v1 passes dry-run
    # (simulated depth contact on bottle top) while missing the tighter real-physics grasp window
    # (z_offset = +0.024 lands near bottle top z=0.099 > real z_high=0.092, closing on nothing in real sim!).
    v1_broken_no_await = PICK_BOTTLE_V1_SHALLOW.replace("await robot.send_action", "robot.send_action", 1)
    v1_top_edge = PICK_BOTTLE_V1_SHALLOW.replace("z_offset: float = 0.045,", "z_offset: float = 0.020,")
    v2_centered = PICK_BOTTLE_V2_FIXED

    driver = TabletopFakeDriver(tmp_path / "meshes")
    bottle_uv_head = driver.bottle_pixel("cam_head", z_offset=0.02)

    # Scripted multi-agent model router keyed by system prompt / prompt_cache_key.
    state = {"coder_step": 0, "operator_step": 0, "reuser_step": 0}

    def route_model(payload: dict[str, Any]) -> dict[str, Any]:
        messages = payload.get("messages") or []
        sys_text = ""
        for msg in messages:
            if msg.get("role") == "system":
                content = msg.get("content", "")
                sys_text = content if isinstance(content, str) else json.dumps(content)
                break
        cache_key = str(payload.get("prompt_cache_key") or "")

        # Coding node script (serves Request 1 and Revision Request 2 in one persistent conversation!).
        if "You are a coding node of EMERGE" in sys_text:
            step = state["coder_step"]
            state["coder_step"] += 1
            if step == 0:
                return {
                    "text": "Loading point-and-grasp skill first.",
                    "tool_calls": [{"id": "c1", "name": "use_skill", "arguments": {"name": "point-and-grasp"}}],
                }
            if step == 1:
                # Deliberately submit code missing `await` to verify static check catches it!
                return {
                    "text": "Drafting pick_bottle.",
                    "tool_calls": [{
                        "id": "c2",
                        "name": "write_program",
                        "arguments": {
                            "name": "pick_bottle",
                            "source": v1_broken_no_await,
                            "summary": "draft missing await",
                        },
                    }],
                }
            if step == 2:
                # Fix the static check error and save v1.
                return {
                    "text": "Fixing missing await and saving v1.",
                    "tool_calls": [{
                        "id": "c3",
                        "name": "write_program",
                        "arguments": {
                            "name": "pick_bottle",
                            "source": v1_top_edge,
                            "summary": "initial parameterized bottle pick (v1)",
                        },
                    }],
                }
            if step == 3:
                return {
                    "text": "Dry-running v1 on current snapshot.",
                    "tool_calls": [{
                        "id": "c4",
                        "name": "dry_run_program",
                        "arguments": {
                            "name": "pick_bottle",
                            "version": 1,
                            "body": "left",
                            "arm": "left_arm",
                            "params": {"target_pixel": bottle_uv_head},
                        },
                    }],
                }
            if step == 4:
                return {
                    "text": "Dry run v1 passed; delivering to operator.",
                    "tool_calls": [{
                        "id": "c5",
                        "name": "deliver_program",
                        "arguments": {
                            "name": "pick_bottle",
                            "version": 1,
                            "summary": "Approach, descend, close gripper, verify contact and lift bottle 12 cm.",
                            "params_example": {"target_pixel": bottle_uv_head},
                        },
                    }],
                }
            # --- Follow-up revision request (Request 2 in the SAME conversation!) ---
            if step == 5:
                return {
                    "text": "Inspecting previous v1 source to diagnose the shallow grasp miss.",
                    "tool_calls": [{
                        "id": "c6",
                        "name": "read_program",
                        "arguments": {"name": "pick_bottle", "version": 1},
                    }],
                }
            if step == 6:
                return {
                    "text": "Lowering grasp z_offset from +0.020 to -0.025 and saving v2.",
                    "tool_calls": [{
                        "id": "c7",
                        "name": "write_program",
                        "arguments": {
                            "name": "pick_bottle",
                            "source": v2_centered,
                            "summary": "lower grasp height into bottle body center (v2)",
                        },
                    }],
                }
            if step == 7:
                return {
                    "text": "Dry-running v2 on current snapshot.",
                    "tool_calls": [{
                        "id": "c8",
                        "name": "dry_run_program",
                        "arguments": {
                            "name": "pick_bottle",
                            "version": 2,
                            "body": "left",
                            "arm": "left_arm",
                            "params": {"target_pixel": bottle_uv_head},
                        },
                    }],
                }
            if step == 8:
                return {
                    "text": "Dry run v2 passed with strong depth contact; delivering v2.",
                    "tool_calls": [{
                        "id": "c9",
                        "name": "deliver_program",
                        "arguments": {
                            "name": "pick_bottle",
                            "version": 2,
                            "summary": "Fixed bottle pick lowered to body center with grasp verification and 12 cm lift.",
                            "params_example": {"target_pixel": bottle_uv_head},
                        },
                    }],
                }
            return {"text": "Done."}

        # Second-stage reuser robot_agent script.
        if "/reuser@" in cache_key:
            step = state["reuser_step"]
            state["reuser_step"] += 1
            if step == 0:
                return {
                    "text": "Checking existing saved programs in this conversation.",
                    "tool_calls": [{"id": "r1", "name": "list_programs", "arguments": {}}],
                }
            if step == 1:
                return {
                    "text": "Found pick_bottle v2 ready for reuse.",
                    "tool_calls": [{
                        "id": "r2",
                        "name": "finish",
                        "arguments": {
                            "outcome": "success",
                            "reason": "verified pick_bottle v1 and v2 are persisted and reusable across stages",
                        },
                    }],
                }
            return {"text": "Finished."}

        # Primary operator robot_agent script.
        step = state["operator_step"]
        state["operator_step"] += 1
        if step == 0:
            return {
                "text": "Holding left_arm and requesting a pick program from coder.",
                "tool_calls": [
                    {"id": "o1", "name": "hold", "arguments": {"body": "left", "arm": "left_arm"}},
                    {
                        "id": "o2",
                        "name": "send_to_node",
                        "arguments": {
                            "node": "coder",
                            "request": {
                                "body": "left",
                                "arm": "left_arm",
                                "goal": "approach the red bottle from above, close gripper, verify contact and lift 12 cm",
                                "done_when": "gripper reading > 0.25 after closing and bottle lifted 12 cm",
                                "target_hint": f"red bottle near cam_head pixel {bottle_uv_head}",
                            },
                        },
                    },
                    {"id": "o3", "name": "wait_for_message", "arguments": {"seconds": 30}},
                ],
            }
        if step == 1:
            return {
                "text": "Preview of v1 received; running pick_bottle v1 on the real robot.",
                "tool_calls": [{
                    "id": "o4",
                    "name": "run_program",
                    "arguments": {
                        "program": "pick_bottle",
                        "version": 1,
                        "params": {"target_pixel": bottle_uv_head},
                    },
                }],
            }
        if step == 2:
            # v1 missed on real robot -> send failure report back to coder for v2!
            return {
                "text": "v1 closed on nothing (gripper=0.19) because grasp height was too high; requesting v2.",
                "tool_calls": [
                    {
                        "id": "o5",
                        "name": "send_to_node",
                        "arguments": {
                            "node": "coder",
                            "request": {
                                "body": "left",
                                "arm": "left_arm",
                                "goal": "pick up the red bottle and lift 12 cm",
                                "done_when": "gripper reading > 0.25 and bottle lifted 12 cm",
                                "program": "pick_bottle",
                                "previous_version": 1,
                                "failure_report": (
                                    "v1 failed grasp check: gripper closed on nothing (0.190 <= 0.25) at grasp_z=0.126; "
                                    "lower the grasp height into the middle of the bottle body."
                                ),
                            },
                        },
                    },
                    {"id": "o6", "name": "wait_for_message", "arguments": {"seconds": 30}},
                ],
            }
        if step == 3:
            return {
                "text": "Preview of v2 looks aligned on bottle center; running pick_bottle v2.",
                "tool_calls": [{
                    "id": "o7",
                    "name": "run_program",
                    "arguments": {
                        "program": "pick_bottle",
                        "version": 2,
                        "params": {"target_pixel": bottle_uv_head},
                    },
                }],
            }
        if step == 4:
            return {
                "text": "pick_bottle v2 succeeded and lifted the bottle cleanly.",
                "tool_calls": [{
                    "id": "o8",
                    "name": "finish",
                    "arguments": {
                        "outcome": "success",
                        "reason": "picked red bottle with pick_bottle v2 after iterating from v1 failure (gripper=0.54)",
                    },
                }],
            }
        return {"text": "Done."}

    server = _ScriptedOpenAIServer(route_model)
    base_url = server.start()

    async def run_e2e() -> None:
        config = WorkspaceConfig(
            providers=ProvidersConfig(openai=OpenAIProviderConfig(base_url=base_url, api_key="sk-test-key")),
            model=ModelConfig(
                provider="openai",
                api_mode="chat_completions",
                name="fake-coding-model",
                limit=ModelLimit(context=128000, output=16384),
                options=ModelOptions(temperature=0.0, max_output_tokens=4096, reasoning_effort=""),
            ),
            agent=AgentConfig(permission_mode="full"),
            runtime=RuntimeConfig(stop_timeout=10.0),
            nodes=[],
        )
        config._workspace = workspace
        app = await Application.create(workspace, new_session=True, check_model=False, config=config)
        assert app.session_dir is not None and app.runtime is not None and app.registry is not None
        sim_thread: threading.Thread | None = None
        try:
            sim_thread = _start_sim_thread(driver, app.session_dir)
            # Stage 1: operator <-> coder connected graph.
            builder = GraphBuilder(app.registry)
            builder.add_node(
                "operator",
                "robot_agent",
                description="pick up the red bottle using left_arm",
                params={"body": "left", "task": "Use left_arm to pick up the red bottle and lift it 12 cm."},
            )
            builder.add_node(
                "coder",
                "coding",
                description="write, dry-run and revise robot action programs for operator",
            )
            builder.connect_nodes("operator", "coder")
            # Stage 2 node starts after operator succeeds to verify cross-stage reuse.
            builder.add_node(
                "reuser",
                "robot_agent",
                description="verify saved programs persist for later stages",
                params={"body": "left", "task": "Check list_programs for reusable programs."},
                start_edges=(StartEdge(sources=(StartSource(node="operator", outcome="success"),)),),
            )
            graph = builder.build()

            run = await app.runtime.start_run(graph)
            deadline = time.monotonic() + 60.0
            while True:
                status = await app.runtime.status(run.run_id)
                if all(node.state in {"finished", "failed", "stopped", "skipped"} for node in status.nodes):
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"run did not settle in 60 s: {status.nodes}")
                await asyncio.sleep(0.1)
            by_id = {node.node_id: node for node in status.nodes}

            assert by_id["operator"].state == "finished", by_id["operator"]
            assert by_id["operator"].outcome == "success"
            assert by_id["coder"].state == "finished", by_id["coder"]
            assert by_id["coder"].outcome == "done"
            assert "handled 2 request(s), delivered 2 program(s)" in (by_id["coder"].reason or "")
            assert by_id["reuser"].state == "finished", by_id["reuser"]
            assert by_id["reuser"].outcome == "success"

            # Verify real robot state: bottle grasped and lifted!
            assert driver.is_success() is True
            assert driver.bottle_grasped is True
            assert driver.bottle_pos[2] >= 0.14

            # Verify versioned program files persisted in session folder.
            assert list_program_versions(app.session_dir, "pick_bottle") == [1, 2]
            meta1, _, _ = read_program_record(app.session_dir, "pick_bottle", 1)
            meta2, _, _ = read_program_record(app.session_dir, "pick_bottle", 2)
            assert meta1.dry_run is not None and meta1.dry_run.ok is True
            assert meta2.dry_run is not None and meta2.dry_run.ok is True

            # Verify both node logs exist and captured messages & refs.
            coder_log = (
                app.session_dir / "runs" / run.run_id / "nodes" / "coder" / "coder@v0" / "node.log"
            ).read_text(encoding="utf-8")
            operator_log = (
                app.session_dir / "runs" / run.run_id / "nodes" / "operator" / "operator@v0" / "node.log"
            ).read_text(encoding="utf-8")
            assert "write_program" in coder_log
            assert "dry_run_program" in coder_log
            assert "deliver_program" in coder_log
            assert "ref: coder@v0/programs/" in coder_log
            assert "run_program" in operator_log
            assert "⇐ coder · message" in operator_log

            # Optional artifact export for external inspection / report generation.
            export_dir = os.environ.get("EMERGE_CODING_ARTIFACTS_DIR")
            if export_dir:
                out = Path(export_dir)
                out.mkdir(parents=True, exist_ok=True)
                if meta1.dry_run.preview_image:
                    shutil.copyfile(app.session_dir / meta1.dry_run.preview_image, out / "dry_run_preview_v1.png")
                if meta2.dry_run.preview_image:
                    shutil.copyfile(app.session_dir / meta2.dry_run.preview_image, out / "dry_run_preview_v2.png")
                obs_root = app.session_dir / "robot" / "left" / "obs"
                ticks = sorted((int(p.name) for p in obs_root.iterdir() if p.name.isdigit()))
                if ticks:
                    shutil.copyfile(obs_root / str(ticks[0]) / "cam_head.jpg", out / "sim_initial_head.jpg")
                    shutil.copyfile(obs_root / str(ticks[0]) / "cam_left_wrist.jpg", out / "sim_initial_wrist.jpg")
                    # Snapshot after v1 failed close (tick 3) and after v2 final lift (last tick).
                    if len(ticks) >= 4:
                        shutil.copyfile(obs_root / str(ticks[3]) / "cam_head.jpg", out / "sim_v1_fail_head.jpg")
                    shutil.copyfile(obs_root / str(ticks[-1]) / "cam_head.jpg", out / "sim_v2_success_head.jpg")
                    shutil.copyfile(obs_root / str(ticks[-1]) / "cam_left_wrist.jpg", out / "sim_v2_success_wrist.jpg")
                (out / "coder_node.log").write_text(coder_log, encoding="utf-8")
                (out / "operator_node.log").write_text(operator_log, encoding="utf-8")
                (out / "e2e_summary.json").write_text(
                    json.dumps(
                        {
                            "ticks": ticks,
                            "bottle_final_pos": driver.bottle_pos.tolist(),
                            "bottle_grasped": driver.bottle_grasped,
                            "gripper_final": driver.get_gripper("left_arm"),
                            "coder_reason": by_id["coder"].reason,
                            "operator_reason": by_id["operator"].reason,
                            "reuser_reason": by_id["reuser"].reason,
                            "program_catalog": program_catalog(app.session_dir),
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )
        finally:
            driver.request_finish()
            if sim_thread is not None:
                sim_thread.join(timeout=5.0)
            await app.aclose()

    try:
        asyncio.run(run_e2e())
    finally:
        server.close()
