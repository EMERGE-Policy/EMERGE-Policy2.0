"""What one arm measured before and after an action, and how far it ended from the command.

Both poses and the command are in the body's frame. The fingers give evidence only: even a gap after
closing cannot say that the intended object is in the grasp, or that it will stay there.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np

from robot.base.protocol.frames import pose_to_body, pose_to_world

# Signed axes of the gripper's own frame, numbered from 1 (x), as in docs/robot-interface.md, section 6.2.
_SLIDES = {"ego_move_forward": 1, "ego_move_backward": -1, "ego_move_left": 2, "ego_move_right": -2,
           "ego_move_up": 3, "ego_move_down": -3}
_TURNS = {"ego_turn_left": 3, "ego_turn_right": -3, "ego_tilt_up": -2, "ego_tilt_down": 2,
          "ego_twist_left": -1, "ego_twist_right": 1}
# The X5 reads about 0.185 closed on nothing. Allow the same margin as the planner (section 6.2).
_X5_EMPTY = 0.20


@dataclass(frozen=True, slots=True)
class Motion:
    """End-to-end displacement, shortest turn, command errors where defined, and measured openings."""

    delta_cm: tuple[float, float, float]
    distance_cm: float
    rotation_deg: float
    position_error_cm: float | None
    orientation_error_deg: float | None
    max_joint_error_deg: float | None
    gripper_before: float
    gripper_after: float
    contact: Literal["possible contact", "consistent with empty closure"] | None

    def caption(self) -> str:
        """The measurements on the comparison image."""
        text = f"EE {self.distance_cm:.2f} cm, {self.rotation_deg:.1f} deg"
        if self.position_error_cm is not None:
            text += f" | goal error {self.position_error_cm:.2f} cm, {self.orientation_error_deg:.1f} deg"
        if self.max_joint_error_deg is not None:
            text += f" | max joint error {self.max_joint_error_deg:.1f} deg"
        return text + f" | gripper {self.gripper_before:.3f} -> {self.gripper_after:.3f}"

    def summary(self) -> str:
        """The message also says which way the arm moved and what closing suggests."""
        xyz = ", ".join(f"{d:+.2f}" for d in self.delta_cm)
        opening = f" ({self.contact})" if self.contact else ""
        return f"{self.caption()}{opening} | body xyz change [{xyz}] cm"


def compare_motion(
    before: dict[str, Any], after: dict[str, Any], action: dict[str, Any], arm_description: str
) -> Motion:
    """Compare one arm's entries from `read_state` against the recorded action and the arm's words in body.json.

    A rejected action can still carry a usable goal. Never interpret its opening as the result of a close.
    """
    start, end = before["ee_pose"], after["ee_pose"]
    delta = (np.subtract(end[:3], start[:3]) * 100).tolist()
    kind, parameters = action["action_type"], action["parameters"]
    goal = _goal(start, kind, parameters)
    joint_error = None
    if kind == "move_joints":
        joints = after["joint_positions"]
        target = _vector(parameters.get("joints"), len(joints))
        if target is not None and joints:
            joint_error = math.degrees(max(abs(a - b) for a, b in zip(joints, target, strict=True)))
    contact = None
    command = parameters.get("gripper")
    if (action["status"] == "completed" and kind in ("set_gripper", "move_ee", "move_joints")
            and "ARX X5" in arm_description and isinstance(command, (int, float)) and 0 <= command <= _X5_EMPTY):
        contact = "possible contact" if after["gripper"] > _X5_EMPTY else "consistent with empty closure"
    return Motion(
        delta_cm=tuple(delta),
        distance_cm=math.hypot(*delta),
        rotation_deg=_turn(start, end),
        position_error_cm=math.dist(end[:3], goal[:3]) * 100 if goal is not None else None,
        orientation_error_deg=_turn(end, goal) if goal is not None else None,
        max_joint_error_deg=joint_error,
        gripper_before=before["gripper"],
        gripper_after=after["gripper"],
        contact=contact,
    )


def _turn(a: list[float], b: list[float]) -> float:
    """Shortest angle in degrees. Opposite signs of a quaternion denote the same orientation."""
    relative = pose_to_body(a, b)
    return math.degrees(2 * math.atan2(math.hypot(*relative[4:]), abs(relative[3])))


def _vector(value: Any, size: int) -> list[float] | None:
    """A numeric target, or None for malformed parameters recorded on a failed action."""
    try:
        array = np.asarray(value, dtype=float)
    except (TypeError, ValueError):
        return None
    return array.tolist() if array.shape == (size,) and np.isfinite(array).all() else None


def _goal(start: list[float], kind: str, parameters: dict[str, Any]) -> list[float] | None:
    """The commanded end-effector pose, if any. Ego actions start at the last measured grasp point."""
    if kind == "move_ee":
        pose = _vector(parameters.get("pose"), 7)
        return pose if pose is not None and math.hypot(*pose[3:]) > 1e-6 else None
    if kind not in _SLIDES and kind not in _TURNS:
        return None
    amount = parameters.get("cm" if kind in _SLIDES else "degrees")
    if isinstance(amount, bool) or not isinstance(amount, (int, float)) or not 0 < amount < math.inf:
        return None
    local = [0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0]
    if kind in _SLIDES:
        axis = _SLIDES[kind]
        local[abs(axis) - 1] = math.copysign(amount / 100, axis)
    else:
        axis = _TURNS[kind]
        half = math.copysign(math.radians(amount) / 2, axis)
        local[3], local[3 + abs(axis)] = math.cos(half), math.sin(half)
    return pose_to_world(start, local)
