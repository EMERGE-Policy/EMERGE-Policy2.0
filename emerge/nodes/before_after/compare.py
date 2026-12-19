"""Compare an execution's two published snapshots without using a model or controlling an arm."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from emerge.nodes.before_after.vision import Motion, View, estimate
from robot import RobotClient
from robot.base.protocol.frames import pose_matrix

logger = logging.getLogger(__name__)

# BGR colours for the two overlays.
_HAND = (244, 211, 71)
_OBJECT = (64, 183, 255)
_WHITE = (246, 244, 238)
_DARK = (41, 30, 22)


def difference(a: np.ndarray, b: np.ndarray) -> tuple[float, float]:
    """Translation in cm and shortest rotation in degrees, invariant to quaternion sign."""
    translation = np.linalg.norm(b[:3, 3] - a[:3, 3])
    cosine = (np.trace(a[:3, :3].T @ b[:3, :3]) - 1) / 2
    return float(100 * translation), float(np.degrees(np.arccos(np.clip(cosine, -1, 1))))


def _goal(action: dict[str, Any], actual: np.ndarray) -> str:
    if action["action_type"] != "move_ee":
        return "no pose goal"
    try:
        pose = np.asarray(action["parameters"].get("pose"), dtype=float)
    except (TypeError, ValueError):
        return "invalid goal"
    if pose.shape != (7,) or not np.isfinite(pose).all() or np.linalg.norm(pose[3:]) < 1e-6:
        return "invalid goal"
    cm, deg = difference(actual, pose_matrix(pose))
    within = cm <= 1.0 and deg <= 5.0
    return f"error {cm:.2f} cm / {deg:.1f} deg ({'within' if within else 'outside'} 1 cm, 5 deg)"


def _grip(action: dict[str, Any], openings: tuple[float, float], empty: float) -> str:
    """Interpret only a full close. A residual gap alone cannot prove a stable grasp."""
    first, last = openings
    command = action["parameters"].get("gripper")
    note = f"{first:.2f} -> {last:.2f}"
    if action["status"] == "failed":
        return note + ", action failed"
    if not isinstance(command, (int, float)) or not 0 <= command <= 0.01:
        return note
    if last <= empty:
        return note + ", near empty closure"
    if last >= first - 0.01:
        return note + ", no clear closure"
    return note + ", possible contact"


def compare(
    client: RobotClient, record: dict[str, Any], arm: str, output: Path, empty: float = 0.20,
) -> str:
    """Write one annotated image when available and return the message for the sender."""
    ticks = (record["before_tick"], record["tick"])
    action = record["actions"][arm]
    title = f"{client.body} / {arm} / {action['action_type']} ({action['status']})"
    prefix = f"[{ticks[0]} -> {ticks[1]}] {title}"
    states = [client.read_state(t) for t in ticks]
    if any(s is None or arm not in s["arms"] for s in states):
        return f"{prefix}. Missing arm state, comparison unavailable."
    a, b = (s["arms"][arm] for s in states)
    poses = pose_matrix(a["ee_pose"]), pose_matrix(b["ee_pose"])
    openings = a["gripper"], b["gripper"]
    cm, deg = difference(*poses)
    hand = f"{cm:.2f} cm / {deg:.1f} deg"
    goal = _goal(action, poses[1])
    grip = _grip(action, openings, empty)
    obj = Motion("unknown (no common camera)")
    cameras = [(client.read_observation(t) or {}).get("cameras", {}) for t in ticks]
    common = cameras[0].keys() & cameras[1].keys()
    if common:
        name = min(common, key=lambda n: (n != "cam_head", not cameras[0][n].get("depth"), n))
        try:
            views = View.read(cameras[0][name]), View.read(cameras[1][name])
        except (OSError, ValueError, KeyError, cv2.error):
            return f"{prefix} hand {hand}, {goal}. Grip {grip}, object unknown (unreadable image)."
        try:
            parts = client.read_body()["grippers"].get(arm, [])
            obj = estimate(views, poses, parts, openings)
        except (ValueError, KeyError, OSError, np.linalg.LinAlgError, cv2.error):
            logger.warning("Could not estimate object motion for %s", prefix, exc_info=True)
            obj = Motion("unknown (geometry unavailable)")
        image = _panel(f"{title}    /    {name}", ticks, views, poses, obj, hand, goal, grip)
        output.parent.mkdir(parents=True, exist_ok=True)
        if not cv2.imwrite(str(output), image):
            raise OSError(f"could not write {output}")
    return f"{prefix} hand {hand}, {goal}. Grip {grip}, object {obj.note}."


def _panel(
    title: str, ticks: tuple[int, int], views: tuple[View, View], poses: tuple[np.ndarray, np.ndarray],
    obj: Motion, hand: str, goal: str, grip: str,
) -> np.ndarray:
    """Show both originals with matching markers. Draw both displacements in the final camera frame."""
    width = 600
    height = min(600, round(width * views[0].image.shape[0] / views[0].image.shape[1]))
    canvas = np.full((height + 202, width * 2 + 48, 3), _DARK, np.uint8)

    def label(text: str, x: int, y: int, color: tuple[int, ...] = _WHITE, scale: float = 0.57) -> None:
        cv2.putText(canvas, text, (x, y), cv2.FONT_HERSHEY_SIMPLEX, scale, color, 1, cv2.LINE_AA)

    label(title, 18, 31, scale=0.72)
    for i, view in enumerate(views):
        left = 16 + i * (width + 16)
        label(f"{('BEFORE', 'AFTER')[i]}     TICK {ticks[i]}", left, 66, _HAND)
        frame = cv2.resize(view.image, (width, height))
        scale = np.array([width / view.image.shape[1], height / view.image.shape[0]])
        for start, end, color, radius in (
            (poses[0][:3, 3], poses[1][:3, 3], _HAND, 13), (obj.start, obj.end, _OBJECT, 7),
        ):
            point = (start, end)[i]
            uv = view.project(point) if point is not None else None
            if uv is None:
                continue
            dst = tuple(np.round(uv * scale).astype(int))
            src = view.project(start) if i else None
            for ink, thickness in ((_DARK, 5), (color, 2)):
                if src is not None and np.linalg.norm(src * scale - dst) > 5:
                    origin = tuple(np.round(src * scale).astype(int))
                    cv2.arrowedLine(frame, origin, dst, ink, thickness, cv2.LINE_AA, tipLength=0.17)
                cv2.circle(frame, dst, radius, ink, thickness, cv2.LINE_AA)
        canvas[80:80 + height, left:left + width] = frame
    label(f"HAND     {hand}", 18, height + 116, _HAND, 0.66)
    label(f"OBJECT     {obj.note}", width + 32, height + 116, _OBJECT, 0.66)
    label(f"Goal    {goal}", 18, height + 149)
    label(f"Grip    {grip}", width + 32, height + 149)
    label("Hand and goal from arm state     /     Object estimated from a visible RGB-D patch", 18, height + 183,
          (191, 177, 159), 0.5)
    return canvas
