"""The users' side of the robot: `RobotClient`, one body read and acted on through the conversation's robot
folder, and `body_names`, the bodies there are."""

from robot.base.client.robot_client import ActionCompletion, RobotClient, body_names

__all__ = ["ActionCompletion", "RobotClient", "body_names"]
