"""Evidence from the two ends of an attempted lift, in a common, upright body frame."""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import numpy as np

# Below 3 cm a lift is too short to interpret; allow 2 cm uncertainty in matching a surface point.
MIN_LIFT = 0.03
POINT_TOLERANCE = 0.02
CLOSED = 0.10


def compare_lift(
    before: dict[str, Any], after: dict[str, Any], target_points: Sequence[Sequence[float]] | None = None,
) -> dict[str, Any]:
    """Compare measured end effector positions, jaw openings and optional matched object points.

    The caller chooses one recognizable feature on the same rigid object at both ends. Surface disappearance
    or a different point exposed behind a moving object does not establish an object displacement.
    """
    delta = np.asarray(after["ee_pose"][:3], dtype=float) - before["ee_pose"][:3]
    opening = float(after["gripper"])
    target = None if target_points is None else np.asarray(target_points[1]) - target_points[0]
    signal = "insufficient"
    if delta[2] >= MIN_LIFT:
        if target is not None:
            if np.linalg.norm(target) <= POINT_TOLERANCE:
                signal = "target_stayed"
            elif target[2] >= MIN_LIFT and np.linalg.norm(target - delta) <= POINT_TOLERANCE:
                signal = "target_followed"
        elif opening <= CLOSED:
            signal = "near_closed_after_lift"
        elif opening < 0.70:
            signal = "partial_opening_after_lift"
    return {
        "ee_delta_m": delta.tolist(), "ee_distance_m": float(np.linalg.norm(delta)),
        "gripper_before": before["gripper"], "gripper_after": opening,
        "target_delta_m": None if target is None else target.tolist(), "lift_evidence": signal,
    }
