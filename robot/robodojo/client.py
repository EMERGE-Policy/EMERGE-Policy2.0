"""`RoboDojoClient`: a RobotClient with one helper per RoboDojo action.

Each helper sends one action to one arm and returns its id at once, like `send_action`; `step` is the tick of the
observation the decision was made on. What each action does is the driver's ACTIONS (the body's `actions`); the
helpers only spell out its parameters, with the driver's own defaults.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from robot.base.client.robot_client import RobotClient
from robot.robodojo.driver import DEFAULT_TICKS


class RoboDojoClient(RobotClient):
    def move_joints(self, arm: str, joints: Sequence[float], step: int, *, gripper: float | None = None,
                    ticks: int = DEFAULT_TICKS["move_joints"]) -> str:
        """Move `arm` in a straight line in joint space to `joints` (6 angles, rad) over `ticks` ticks."""
        parameters: dict[str, Any] = {"joints": [float(x) for x in joints], "ticks": ticks}
        if gripper is not None:
            parameters["gripper"] = float(gripper)
        return self._send(arm, "move_joints", parameters, step)

    def move_ee(self, arm: str, pose: Sequence[float], step: int, *, gripper: float | None = None,
                ticks: int = DEFAULT_TICKS["move_ee"]) -> str:
        """Move `arm`'s end effector to `pose` ([x, y, z, qw, qx, qy, qz], in the body's frame) over `ticks` ticks."""
        parameters: dict[str, Any] = {"pose": [float(x) for x in pose], "ticks": ticks}
        if gripper is not None:
            parameters["gripper"] = float(gripper)
        return self._send(arm, "move_ee", parameters, step)

    def set_gripper(self, arm: str, opening: float, step: int, *, ticks: int = DEFAULT_TICKS["set_gripper"]) -> str:
        """Open (1) or close (0) `arm`'s gripper, or anything between, over `ticks` ticks."""
        return self._send(arm, "set_gripper", {"gripper": float(opening), "ticks": ticks}, step)

    def stay(self, arm: str, step: int, *, ticks: int = DEFAULT_TICKS["stay"]) -> str:
        """Keep `arm` where it was last commanded for `ticks` ticks (an action, not RobotClient.hold)."""
        return self._send(arm, "stay", {"ticks": ticks}, step)

    def _send(self, arm: str, action_type: str, parameters: dict[str, Any], step: int) -> str:
        return self.send_action({arm: {"action_type": action_type, "parameters": parameters}}, step)[arm]
