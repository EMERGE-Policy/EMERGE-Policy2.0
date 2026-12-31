"""`TableGraspOperatorNode`: an operating node without a model that grasps an object off a real table, for checking
the nodes that work for one in a real simulation (RoboDojo), where no script knows where things are.

It finds the object in a fixed camera's depth, as a person reading the image would: the table is the most common
height the camera sees; what stands TALLEST at most above it, within REACH of the arm's base, FRONT of it at least
(the body's +x, away from the robot: between and behind the bases stands the robot itself) and away from its own
gripper, is an object, and the piece of it nearest the gripper is the one to take. Its middle and top give the grasp
point, the narrow way across it the way the fingers close, from straight above.

Then it acts as an operating node does, holding its arm, one action at a time, each waited for, and after each it
waits, `wait` seconds at most, for a message from a node connected to it, the arm still held, so the world waits too:

    above        the gripper open, PREGRASP above the grasp; the first of the four ways round it that the arm reaches
    down         to the grasp
    close        on the object
    lift         LIFT up
    aside        sideways by the arm's own left (`ego_move_left`), an action that says no pose
    open         the object falls
    close again  on nothing

What it sent, how each action ended, and what came back with how long it took and the images its refs hold, go to
`operator.json` in its artifacts folder, the object it found first. It ends with success once every action it sent
had its message, failure otherwise.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import cv2
import numpy as np
from pydantic import BaseModel, ConfigDict
from robot import RobotClient
from robot.base.protocol.actions import UNFINISHED
from robot.base.protocol.frames import matrix_pose

from emerge.graph.node import Node, NodeContext, Outcome

# How high above the table something must stand to be an object, and how high at most, metres.
LOWEST, TALLEST = 0.012, 0.15
# How far from the arm's base, in the body's frame and across the table, an object may lie: what the arm reaches;
# and how far in front of it (along the body's +x) at least.
REACH = (0.15, 0.65)
FRONT = 0.12
# How far from the gripper as it stands points are its own, metres.
OWN = 0.12
# How far above the grasp the gripper comes in from, how far it lifts, and how far aside it goes, metres.
PREGRASP, LIFT, ASIDE = 0.10, 0.12, 0.06
# The fewest pixels a piece of an object shows.
_PIXELS = 60
# Seconds between two looks at whether an action has ended.
_POLL = 0.05


class TableGraspOperatorNode(Node):
    name = "table_grasp_operator"
    description = (
        "Grasps the object nearest its arm off the table, lifts it, moves it aside and lets it go; keeps what comes "
        "back after each action."
    )
    acts_on_environment = True
    outcomes = ("success", "failure")

    class Params(BaseModel):
        model_config = ConfigDict(extra="forbid")

        body: str
        arm: str
        camera: str = "cam_head"
        wait: float = 60.0

    async def run(self, ctx: NodeContext) -> Outcome:
        assert isinstance(self.params, TableGraspOperatorNode.Params)
        params = self.params
        robot = RobotClient(ctx.session_dir, params.body, run=ctx.run_id, node=ctx.node_id)
        robot.hold(params.arm)
        found = _find_object(robot, params.arm, params.camera)
        record: dict[str, Any] = {
            "object": {key: np.asarray(value).tolist() for key, value in found.items()},
            "steps": [],
        }

        async def act(action_type: str, parameters: dict[str, Any]) -> dict[str, Any]:
            robot.send_action({params.arm: {"action_type": action_type, "parameters": parameters}})
            while robot.read_action(params.arm)["status"] in UNFINISHED:
                await asyncio.sleep(_POLL)
            ended = time.monotonic()
            action = robot.read_action(params.arm)
            messages: list[dict[str, Any]] = []
            while not messages and time.monotonic() - ended < params.wait:
                await ctx.wait_for_message(params.wait)
                for message in await ctx.take_messages():
                    images = [str(path) for ref in message.refs for path in sorted(ctx.ref_dir(ref).iterdir())]
                    messages.append({"sender": message.sender, "text": message.text, "images": images,
                                     "after_seconds": time.monotonic() - ended})
            record["steps"].append({"action": action, "messages": messages})
            return action

        # The fingers close across the object's narrow way; of the four ways round, the first the arm reaches.
        across = found["across"]
        ways = [across, -across, np.array([-across[1], across[0], 0.0]), np.array([across[1], -across[0], 0.0])]
        grasp = None
        for way in ways:
            pose = _down(found["grasp"], way)
            above = pose.copy()
            above[2, 3] += PREGRASP
            if (await act("move_ee", {"pose": matrix_pose(above), "gripper": 1.0}))["status"] == "completed":
                grasp = pose
                break
        if grasp is not None:
            await act("move_ee", {"pose": matrix_pose(grasp)})
            await act("set_gripper", {"gripper": 0.0})
            lifted = grasp.copy()
            lifted[2, 3] += LIFT
            await act("move_ee", {"pose": matrix_pose(lifted)})
            await act("ego_move_left", {"cm": ASIDE * 100})
            await act("set_gripper", {"gripper": 1.0})
            await act("set_gripper", {"gripper": 0.0})
        robot.release(params.arm)
        (ctx.artifacts_dir / "operator.json").write_text(json.dumps(record, indent=2, ensure_ascii=False))
        if grasp is None:
            return Outcome("failure", "the arm reaches no way down onto the object")
        if all(step["messages"] for step in record["steps"]):
            return Outcome("success", f"every one of {len(record['steps'])} action(s) had its message")
        return Outcome("failure", "an action had no message")


def _find_object(robot: RobotClient, arm: str, camera: str) -> dict[str, np.ndarray]:
    """The object nearest the arm's gripper on the table, as `camera`'s latest depth shows it: its grasp point and
    the way across it the fingers close (in the body's frame), the table's height and the object's top."""
    entry = robot.read_observation()["cameras"][camera]
    with np.load(entry["depth"]) as archive:
        depth = archive["depth"].astype(float)
    intrinsics, to_body = np.asarray(entry["intrinsics"]), np.asarray(entry["extrinsics"])
    rows, columns = np.indices(depth.shape)
    local = np.stack(((columns - intrinsics[0, 2]) * depth / intrinsics[0, 0],
                      (rows - intrinsics[1, 2]) * depth / intrinsics[1, 1], depth), axis=-1)
    cloud = local @ to_body[:3, :3].T + to_body[:3, 3]
    gripper = np.asarray(robot.read_state()["arms"][arm]["ee_pose"][:3])
    flat = np.linalg.norm(cloud[..., :2], axis=-1)
    measured = np.isfinite(depth) & (depth > 0) & (flat > REACH[0]) & (flat < REACH[1]) & (cloud[..., 0] > FRONT)
    heights = cloud[..., 2][measured]
    counts, edges = np.histogram(heights, bins=np.arange(heights.min(), heights.max() + 0.005, 0.005))
    table = edges[np.argmax(counts)] + 0.0025
    standing = measured & (cloud[..., 2] > table + LOWEST) & (cloud[..., 2] < table + TALLEST)
    standing &= np.linalg.norm(cloud - gripper, axis=-1) > OWN
    pieces, labels, stats, _ = cv2.connectedComponentsWithStats(standing.astype(np.uint8), connectivity=8)
    candidates = [label for label in range(1, pieces) if stats[label, cv2.CC_STAT_AREA] >= _PIXELS]
    if not candidates:
        raise RuntimeError(f"{camera} shows nothing standing on the table within reach")
    nearest = min(candidates, key=lambda label: np.linalg.norm(np.median(cloud[labels == label], 0)[:2] - gripper[:2]))
    points = cloud[labels == nearest]
    middle, top = np.median(points, 0), np.percentile(points[:, 2], 90)
    flat_points = points[:, :2] - middle[:2]
    _, vectors = np.linalg.eigh(flat_points.T @ flat_points)
    across = np.array([*vectors[:, 0], 0.0])
    grasp = np.array([middle[0], middle[1], max(table + 0.018, top - 0.025)])
    return {"grasp": grasp, "across": across, "table": np.array(table), "top": np.array(top)}


def _down(point: np.ndarray, across: np.ndarray) -> np.ndarray:
    """The end effector at `point` pointing straight down, its fingers closing along `across`."""
    pose = np.eye(4)
    x = np.array([0.0, 0.0, -1.0])
    y = across / np.linalg.norm(across)
    pose[:3, :3] = np.column_stack((x, y, np.cross(x, y)))
    pose[:3, 3] = point
    return pose

