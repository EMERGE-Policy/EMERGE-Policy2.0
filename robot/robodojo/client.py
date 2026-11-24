"""`RoboDojoClient`: a RobotClient with one helper per RoboDojo action.

Each helper sends one action to one arm and returns its id at once, like `send_action`. What each action does
is the driver's ACTIONS (the body's `actions`); the helpers only spell out its parameters. None of them says for
how long: the driver works that out from how far the arm has to go.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from robot.base.client.robot_client import RobotClient


class RoboDojoClient(RobotClient):
    def move_joints(self, arm: str, joints: Sequence[float], *, gripper: float | None = None) -> str:
        """Move `arm` in a straight line in joint space to `joints` (6 angles, rad); the gripper, when given, along."""
        parameters: dict[str, Any] = {"joints": [float(x) for x in joints]}
        if gripper is not None:
            parameters["gripper"] = float(gripper)
        return self._send(arm, "move_joints", parameters)

    def move_ee(self, arm: str, pose: Sequence[float], *, gripper: float | None = None) -> str:
        """Move `arm`'s end effector to `pose` ([x, y, z, qw, qx, qy, qz], in the body's frame); the gripper, when
        given, along."""
        parameters: dict[str, Any] = {"pose": [float(x) for x in pose]}
        if gripper is not None:
            parameters["gripper"] = float(gripper)
        return self._send(arm, "move_ee", parameters)

    def set_gripper(self, arm: str, opening: float) -> str:
        """Open (1) or close (0) `arm`'s gripper, or anything between."""
        return self._send(arm, "set_gripper", {"gripper": float(opening)})

    def stay(self, arm: str) -> str:
        """Keep `arm` where it was last commanded for one tick (an action, not RobotClient.hold)."""
        return self._send(arm, "stay", {})

    def _send(self, arm: str, action_type: str, parameters: dict[str, Any]) -> str:
        return self.send_action({arm: {"action_type": action_type, "parameters": parameters}})[arm]
