"""End-effector motion in the body's frame and evidence from a commanded close.

All poses come from the same body. The driver completing a path says nothing about its accuracy.
A stopped finger tells us about contact, never which object is between the fingers.
"""

from __future__ import annotations

import math
from typing import Any, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict

from robot.base.protocol.frames import pose_matrix, pose_to_world

# Relative commands in the end effector's axes, signed and numbered from one.
_SLIDES = {"forward": 1, "backward": -1, "left": 2, "right": -2, "up": 3, "down": -3}
_TURNS = {"turn_left": 3, "turn_right": -3, "tilt_up": -2, "tilt_down": 2, "twist_left": -1, "twist_right": 1}


class Motion(BaseModel):
    """Measured change, residuals to an explicit goal, and the observed finger opening."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    delta_cm: tuple[float, float, float]
    distance_cm: float
    angle_deg: float
    position_error_cm: float | None
    rotation_error_deg: float | None
    max_joint_error_deg: float | None
    opening_before: float
    opening_after: float
    close: Literal["not_requested", "empty_like", "contact_possible", "uncertain"]


def _angle(first: np.ndarray, second: np.ndarray) -> float:
    """Shortest rotation in degrees, invariant to the signs of the two quaternions."""
    relative = first[:3, :3].T @ second[:3, :3]
    sine = np.linalg.norm(relative - relative.T) / math.sqrt(8)
    return math.degrees(math.atan2(sine, (np.trace(relative) - 1) / 2))


def _goal(start: list[float], kind: str, parameters: dict[str, Any]) -> np.ndarray | None:
    """Commanded pose, including a relative motion from the measured start. A rejected command may be malformed."""
    if kind == "move_ee":
        pose = parameters.get("pose")
        if not isinstance(pose, list) or len(pose) != 7 or not all(_number(x) for x in pose):
            return None
        return pose_matrix(pose) if np.linalg.norm(pose[3:]) > 1e-6 else None
    if not kind.startswith("ego_"):
        return None
    slide = kind.startswith("ego_move_")
    axis = _SLIDES.get(kind[9:]) if slide else _TURNS.get(kind[4:])
    amount = parameters.get("cm" if slide else "degrees")
    if axis is None or not _number(amount) or amount <= 0:
        return None
    move = [0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0]
    signed = math.copysign(amount, axis)
    if slide:
        move[abs(axis) - 1] = signed / 100
    else:
        half = math.radians(signed) / 2
        move[3], move[3 + abs(axis)] = math.cos(half), math.sin(half)
    return pose_matrix(pose_to_world(start, move))


def _number(value: Any) -> bool:
    """A finite number in a command. JSON booleans are not joint targets."""
    return type(value) in (float, int) and math.isfinite(value)


def measure(
    before: dict[str, Any], after: dict[str, Any], action: dict[str, Any], empty_limit: float | None
) -> Motion:
    """Compare a pair of arm states. Only a full close with a known empty reading supports contact evidence."""
    first, last = pose_matrix(before["ee_pose"]), pose_matrix(after["ee_pose"])
    delta = 100 * (last[:3, 3] - first[:3, 3])
    kind, parameters = action["action_type"], action["parameters"]
    goal = _goal(before["ee_pose"], kind, parameters)
    joint_error = None
    if kind in ("move_joints", "go_home"):
        measured = after["joint_positions"]
        joints = parameters.get("joints") if kind == "move_joints" else [0.0] * len(measured)
        if measured and isinstance(joints, list) and len(joints) == len(measured) and all(_number(x) for x in joints):
            joint_error = math.degrees(float(np.max(np.abs(np.asarray(measured) - joints))))

    opening = after["gripper"]
    close = "not_requested"
    command = parameters.get("gripper")
    if kind in ("set_gripper", "move_ee", "move_joints") and _number(command) and command == 0:
        close = "uncertain"
        if action["status"] == "completed" and empty_limit is not None:
            if opening <= empty_limit:
                close = "empty_like"
            elif opening > empty_limit + 0.02 and opening < before["gripper"] - 0.01:
                close = "contact_possible"
    return Motion(
        delta_cm=tuple(delta), distance_cm=float(np.linalg.norm(delta)), angle_deg=_angle(first, last),
        position_error_cm=None if goal is None else 100 * float(np.linalg.norm(last[:3, 3] - goal[:3, 3])),
        rotation_error_deg=None if goal is None else _angle(last, goal), max_joint_error_deg=joint_error,
        opening_before=before["gripper"], opening_after=opening, close=close,
    )
