"""Visual previews of dry-run robot action programs: planned trajectory and 3D gripper ghost on RGB-D views.

Before a `robot_agent` lets a program drive its arm, the coding node renders what the dry run planned onto
the body's camera image(s):

- When `body.json` describes the arm's gripper meshes, the primary planned grasp or target pose is drawn as
  a translucent blue 3D ghost with depth occlusion by reusing `Gripper` (`emerge/nodes/grasp_preview/gripper.py`).
- Every planned end-effector waypoint (`S0` initial pose, approach/pregrasp, grasp, lift) is projected through
  the camera's extrinsics and intrinsics, connected by directional arrows, and annotated with step numbers,
  action names, and the target pose's 3D coordinate axes (`+x` fingers red, `+y` closing green, `+z` up blue).
- A header banner summarizes the program name, version, arm, step count, total planned travel and dry-run
  status (`DRY RUN OK` or `DRY RUN FAILED`).
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from robot import RobotClient
from robot.base.protocol.frames import pose_matrix

from emerge.nodes.coding.programs import DryRunReport, PlannedAction
from emerge.nodes.grasp_preview.gripper import Gripper
from emerge.tools_library.files import resolve_path

# Supersampling factor for anti-aliased lines, contours and gripper ghosts.
_SCALE = 2
# Nearest depth in front of a camera at which a 3D point may be projected, metres.
_MIN_Z = 0.03
# Length of the projected end-effector coordinate triad axes, metres.
_AXIS_LENGTH = 0.045
# Layout and colour palette.
_BG = (28, 30, 36)
_BANNER_OK = (34, 139, 94)
_BANNER_FAIL = (196, 60, 60)
_GAP = 10
_TITLE_FONT = ImageFont.load_default(size=18)
_LABEL_FONT = ImageFont.load_default(size=14)
_STEP_FONT = ImageFont.load_default(size=13)


def render_dry_run_preview(
    session_dir: Path,
    report: DryRunReport,
    *,
    preview_image: str | None = None,
) -> Image.Image | None:
    """Render a side-by-side preview of `report`'s planned actions onto the body's camera image(s).

    Uses `preview_image` alone when specified; otherwise picks up to two informative cameras from the
    latest snapshot (the arm's wrist camera and the primary overview camera). Returns None only when the
    body has no camera images at all.
    """
    robot = RobotClient(session_dir, report.body)
    record = robot.read_body()
    cameras = _select_cameras(session_dir, robot, record, report.arm, preview_image)
    if not cameras:
        return None
    gripper_parts = record["grippers"].get(report.arm) or []
    gripper = Gripper(gripper_parts, 1.0) if gripper_parts else None
    focus_pose = _focus_pose(report)

    panels: list[tuple[str, Image.Image]] = []
    for camera_name, entry in cameras:
        panel = _render_camera_panel(
            entry=entry,
            report=report,
            gripper=gripper,
            focus_pose=focus_pose,
        )
        panels.append((camera_name, panel))

    return _compose_preview(report, panels)


def _select_cameras(
    session_dir: Path,
    robot: RobotClient,
    record: dict[str, Any],
    arm: str,
    preview_image: str | None,
) -> list[tuple[str, dict[str, Any]]]:
    """Choose which camera entries to render: the requested image, or wrist + overview from latest snapshot."""
    if preview_image is not None:
        entry = robot.read_camera(resolve_path(session_dir, preview_image))
        return [(entry["camera"], entry)]
    observation = robot.read_observation()
    if observation is None or not observation["cameras"]:
        return []
    cameras = observation["cameras"]
    wrist = [
        name for name, words in record["cameras"].items()
        if f"on the wrist of {arm}" in words and name in cameras
    ]
    chosen: list[str] = []
    if wrist:
        chosen.append(wrist[0])
    for name in cameras:
        if name not in chosen and not any(f"on the wrist of {other}" in record["cameras"].get(name, "") for other in record["arms"] if other != arm):
            chosen.append(name)
        if len(chosen) == 2:
            break
    if not chosen:
        chosen.append(next(iter(cameras)))
    return [(name, cameras[name]) for name in chosen]


def _focus_pose(report: DryRunReport) -> list[float] | None:
    """The primary pose at which to draw the 3D gripper ghost: the grasp/close pose, else the last move target."""
    for action in report.planned_actions:
        if action.action_type == "set_gripper" and action.gripper_after is not None and action.gripper_after < 0.85:
            return action.target_ee_pose or action.start_ee_pose
        if (
            action.action_type == "move_ee"
            and action.parameters.get("gripper") is not None
            and float(action.parameters["gripper"]) < 0.5
        ):
            return action.target_ee_pose
    for action in reversed(report.planned_actions):
        if action.target_ee_pose is not None:
            return action.target_ee_pose
    return report.final_ee_pose or report.initial_ee_pose


def _render_camera_panel(
    *,
    entry: dict[str, Any],
    report: DryRunReport,
    gripper: Gripper | None,
    focus_pose: list[float] | None,
) -> Image.Image:
    """Render gripper ghost, 3D axes and trajectory arrows onto one camera image."""
    rgb = np.asarray(Image.open(entry["image"]).convert("RGB"))
    height, width = rgb.shape[:2]
    intrinsics = np.asarray(entry["intrinsics"], dtype=np.float64)
    to_cam = np.linalg.inv(np.asarray(entry["extrinsics"], dtype=np.float64))
    canvas = cv2.resize(rgb, (width * _SCALE, height * _SCALE), interpolation=cv2.INTER_LINEAR)

    depth: np.ndarray | None = None
    if entry["depth"] is not None:
        with np.load(entry["depth"]) as archive:
            depth = archive["depth"]

    # Draw translucent 3D gripper ghost at the planned grasp/focus pose when gripper meshes are available.
    if gripper is not None and focus_pose is not None:
        pose_cam = to_cam @ pose_matrix(focus_pose)
        scene_depth = depth if depth is not None else np.full((height, width), np.inf, dtype=np.float32)
        canvas = gripper.draw(canvas, scene_depth, intrinsics, pose_cam)

    # Project the 3D end-effector coordinate triad at the focus pose.
    if focus_pose is not None:
        _draw_triad(canvas, intrinsics, to_cam @ pose_matrix(focus_pose))

    # Build ordered waypoint sequence: initial pose + every planned action on the target arm.
    waypoints: list[tuple[str, list[float], tuple[int, int, int]]] = []
    if report.initial_ee_pose is not None:
        waypoints.append(("S0", report.initial_ee_pose, (230, 230, 230)))
    for action in report.planned_actions:
        if action.arm != report.arm or action.target_ee_pose is None:
            continue
        waypoints.append((f"{action.step}:{_short_action(action)}", action.target_ee_pose, _step_color(action)))

    projected: list[tuple[str, tuple[float, float], tuple[int, int, int]]] = []
    for label, pose, color in waypoints:
        uv = _project(intrinsics, to_cam, np.asarray(pose[:3], dtype=np.float64))
        if uv is not None and -width * 0.2 <= uv[0] <= width * 1.2 and -height * 0.2 <= uv[1] <= height * 1.2:
            projected.append((label, (uv[0] * _SCALE, uv[1] * _SCALE), color))

    # Draw directional arrows between consecutive projected waypoints.
    for (_, p0, _), (_, p1, color) in zip(projected, projected[1:]):
        dist = math.hypot(p1[0] - p0[0], p1[1] - p0[1])
        if dist >= 4.0 * _SCALE:
            cv2.arrowedLine(
                canvas,
                (round(p0[0]), round(p0[1])),
                (round(p1[0]), round(p1[1])),
                color,
                thickness=2 * _SCALE,
                line_type=cv2.LINE_AA,
                tipLength=min(0.32, (16.0 * _SCALE) / dist),
            )

    # Draw waypoint nodes.
    for index, (_, (u, v), color) in enumerate(projected):
        center = (round(u), round(v))
        radius = (7 if index == len(projected) - 1 else 6) * _SCALE
        cv2.circle(canvas, center, radius + 2, (18, 18, 18), -1, cv2.LINE_AA)
        cv2.circle(canvas, center, radius, color, -1, cv2.LINE_AA)

    downsampled = Image.fromarray(cv2.resize(canvas, (width, height), interpolation=cv2.INTER_AREA))
    draw = ImageDraw.Draw(downsampled)
    # Place step labels at downsampled resolution for crisp typography, avoiding edge clipping and overlaps.
    placed: list[tuple[int, int]] = []
    for label, (u_scaled, v_scaled), color in projected:
        bbox = draw.textbbox((0, 0), label, font=_STEP_FONT)
        text_w = bbox[2] - bbox[0] + 6
        text_h = bbox[3] - bbox[1] + 4
        tx = int(np.clip(u_scaled / _SCALE + 9, 4, max(4, width - text_w - 4)))
        ty = int(np.clip(v_scaled / _SCALE - 10, 4, max(4, height - text_h - 4)))
        for px, py in placed:
            if abs(tx - px) < max(text_w, 70) and abs(ty - py) < text_h + 2:
                ty = min(height - text_h - 4, py + text_h + 2)
        placed.append((tx, ty))
        draw.text((tx, ty), label, fill=color, font=_STEP_FONT, stroke_width=2, stroke_fill=(15, 15, 15))
    return downsampled


def _draw_triad(canvas: np.ndarray, intrinsics: np.ndarray, pose_cam: np.ndarray) -> None:
    """Draw the end-effector's +x (red), +y (green) and +z (blue) axes at `pose_cam`."""
    origin_uv = _project_cam(intrinsics, pose_cam[:3, 3])
    if origin_uv is None:
        return
    p0 = (round(origin_uv[0] * _SCALE), round(origin_uv[1] * _SCALE))
    colors = ((255, 80, 80), (80, 235, 120), (90, 175, 255))
    for axis, color in enumerate(colors):
        tip = pose_cam[:3, 3] + _AXIS_LENGTH * pose_cam[:3, axis]
        tip_uv = _project_cam(intrinsics, tip)
        if tip_uv is None:
            continue
        p1 = (round(tip_uv[0] * _SCALE), round(tip_uv[1] * _SCALE))
        cv2.line(canvas, p0, p1, color, thickness=2 * _SCALE, lineType=cv2.LINE_AA)


def _compose_preview(report: DryRunReport, panels: list[tuple[str, Image.Image]]) -> Image.Image:
    """Assemble the top summary banner and camera panels into a single RGB preview PNG."""
    total_cm = sum(action.move_distance_cm or 0.0 for action in report.planned_actions)
    panel_w = max(image.width for _, image in panels)
    panel_h = max(image.height for _, image in panels)
    banner_h = 38
    caption_h = 26
    total_w = len(panels) * panel_w + (len(panels) + 1) * _GAP
    total_h = banner_h + caption_h + panel_h + 2 * _GAP

    out = Image.new("RGB", (total_w, total_h), _BG)
    draw = ImageDraw.Draw(out)
    status_color = _BANNER_OK if report.ok else _BANNER_FAIL
    status_text = "DRY RUN OK" if report.ok else "DRY RUN FAILED"
    draw.rectangle((0, 0, total_w, banner_h), fill=status_color)
    banner = (
        f"{report.program} v{report.version}  |  {report.body}.{report.arm}  |  "
        f"{len(report.planned_actions)} step(s), {total_cm:.1f} cm  |  {status_text}"
    )
    draw.text((_GAP, 9), banner, fill="white", font=_TITLE_FONT)

    for index, (camera_name, image) in enumerate(panels):
        x = _GAP + index * (panel_w + _GAP)
        y = banner_h + _GAP
        draw.text((x, y + 3), camera_name, fill=(225, 228, 236), font=_LABEL_FONT)
        out.paste(image, (x, y + caption_h))
    return out


def _project(intrinsics: np.ndarray, to_cam: np.ndarray, point_body: np.ndarray) -> tuple[float, float] | None:
    point_cam = to_cam[:3, :3] @ point_body + to_cam[:3, 3]
    return _project_cam(intrinsics, point_cam)


def _project_cam(intrinsics: np.ndarray, point_cam: np.ndarray) -> tuple[float, float] | None:
    if point_cam[2] <= _MIN_Z:
        return None
    u = float(intrinsics[0, 0] * point_cam[0] / point_cam[2] + intrinsics[0, 2])
    v = float(intrinsics[1, 1] * point_cam[1] / point_cam[2] + intrinsics[1, 2])
    return (u, v)


def _short_action(action: PlannedAction) -> str:
    if action.action_type == "set_gripper":
        g = action.parameters.get("gripper")
        return f"grip({g})" if g is not None else "grip"
    if action.action_type == "move_ee":
        return "move_ee"
    if action.action_type.startswith("ego_"):
        return action.action_type[4:]
    return action.action_type


def _step_color(action: PlannedAction) -> tuple[int, int, int]:
    if action.action_type == "set_gripper":
        g = action.parameters.get("gripper")
        return (255, 80, 220) if g is not None and float(g) < 0.5 else (255, 210, 75)
    if action.action_type == "move_ee":
        return (70, 215, 255)
    if action.action_type.startswith("ego_move_up") or action.action_type.startswith("ego_move_backward"):
        return (110, 240, 140)
    return (255, 185, 75)
