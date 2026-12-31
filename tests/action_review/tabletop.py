"""`TabletopDriver`: a small simulator behind the robot files, for testing nodes without Isaac Sim.

One body, `solo`, with one arm and two cameras, over a table with one block on it. Everything is boxes, so the
cameras are rendered exactly by casting a ray through every pixel: the table's top at z = 0, the block, and the
gripper's three parts. The body works in the world's frame (no base pose).

    arm         an end effector moved to a pose (`move_ee`) in a straight line, at most STEP a tick; its gripper
                (`set_gripper`, or `gripper` on `move_ee`) at most 0.1 of its opening a tick. Its fingers are as
                the RoboDojo X5's: their inner faces (10.8 × reading - 2) cm apart, so they meet at a reading of
                0.185, and one closed on the block stops at the block's width.
    block       a 4 × 4 × 6 cm box. Closed on, it moves with the gripper; let go, it falls back onto the table.
                Fingers that end a move inside it while it is not held push it out along the move.
    cam_head    fixed, above and in front of the table, looking at the block
    cam_wrist   on the wrist of the arm, looking along the fingers

Its gripper parts are written as STL meshes into a folder of its own, as a driver's would be.
"""

from __future__ import annotations

import json
import math
import tempfile
from pathlib import Path
from typing import Any

import numpy as np
import trimesh

from robot.base.protocol.frames import matrix_pose, pose_matrix
from robot.base.protocol.manifest import Manifest
from robot.base.protocol.snapshots import EndReason
from robot.base.simulation.driver import ActionSpec, GripperPart, RobotDriver

ARM = "arm"
HEAD, WRIST = "cam_head", "cam_wrist"
# How far the end effector moves at most in one tick, metres, and the gripper's command, of its opening.
STEP = 0.01
GRIPPER_STEP = 0.1
# The fingers' inner faces lie FINGER_GAP[0] + FINGER_GAP[1] × reading apart, metres; they meet at MET.
FINGER_GAP = (-0.02, 0.108)
MET = -FINGER_GAP[0] / FINGER_GAP[1]
# The block's half sizes and where it starts, metres.
BLOCK_HALF = np.array([0.02, 0.02, 0.03])
BLOCK_START = np.array([0.45, 0.0, 0.03])
# The gripper's parts in the end effector's frame (x where the fingers point, y the way they close): each a box,
# its centre at an opening of 0, its half sizes, and how far it moves from 0 to fully open.
PARTS = (
    ("palm", (-0.075, 0.0, 0.0), (0.02, 0.05, 0.02), (0.0, 0.0, 0.0)),
    ("finger_left", (-0.012, -0.005, 0.0), (0.025, 0.005, 0.01), (0.0, 0.054, 0.0)),
    ("finger_right", (-0.012, 0.005, 0.0), (0.025, 0.005, 0.01), (0.0, -0.054, 0.0)),
)
# The cameras' image size and intrinsics.
WIDTH, HEIGHT = 320, 240
INTRINSICS = np.array([[280.0, 0.0, 160.0], [0.0, 280.0, 120.0], [0.0, 0.0, 1.0]])
# The wrist camera in the end effector's frame: behind and above the fingers, looking along them; the image's left
# is the gripper's left (+y), its top the gripper's up (+z).
WRIST_MOUNT = np.array([[0.0, 0.0, 1.0, -0.12], [-1.0, 0.0, 0.0, 0.0], [0.0, -1.0, 0.0, 0.05], [0, 0, 0, 1]])
# The end effector pointing straight down, fingers closing along y: the pose it starts in, above the block.
DOWN = np.array([[0.0, 0.0, 1.0], [0.0, 1.0, 0.0], [-1.0, 0.0, 0.0]])
START = np.eye(4)
START[:3, :3] = DOWN
START[:3, 3] = [0.45, 0.0, 0.25]
# Colours, RGB.
_TABLE, _BLOCK, _GRIPPER, _SKY = (150, 150, 140), (200, 40, 40), (70, 70, 85), (40, 40, 60)

ACTIONS = {
    "move_ee": ActionSpec(
        "pose: [x, y, z, qw, qx, qy, qz] of the end effector in this body's frame, metres; gripper: 0..1, optional. "
        "Goes there in a straight line.",
        poses=("pose",),
    ),
    "set_gripper": ActionSpec("gripper: 0..1, 1 is fully open. Stops on what is between the fingers."),
    "stay": ActionSpec("Keeps the arm where it is for one tick."),
}


def look_at(position: list[float], target: list[float]) -> np.ndarray:
    """A camera's 4×4 extrinsics (its OpenCV frame to the world's) at `position`, looking at `target`, the world's
    z up in its image."""
    forward = np.asarray(target, float) - position
    forward /= np.linalg.norm(forward)
    right = np.cross(forward, [0.0, 0.0, 1.0])
    right /= np.linalg.norm(right)
    down = np.cross(forward, right)
    extrinsics = np.eye(4)
    extrinsics[:3, :3] = np.column_stack((right, down, forward))
    extrinsics[:3, 3] = position
    return extrinsics


HEAD_EXTRINSICS = look_at([0.45, -0.45, 0.42], [0.45, 0.0, 0.05])


class TabletopDriver(RobotDriver):
    """The table, the block and the arm; `finished` ends the simulation once set."""

    def __init__(self) -> None:
        self.folder = Path(tempfile.mkdtemp(prefix="tabletop-"))
        self.finished = False
        self.ee = START.copy()
        self.reading = 1.0
        self.block = BLOCK_START.copy()
        # The block's centre in the end effector's frame while the gripper holds it; None when it does not.
        self.held: np.ndarray | None = None
        self.steps = 0
        # Per arm: the action under way, {"id", "poses", "readings", "done"}.
        self.plans: dict[str, dict[str, Any]] = {}
        self._rendered: tuple[int, dict[str, np.ndarray], dict[str, np.ndarray]] | None = None

    # -- the robot -------------------------------------------------------------------

    def arms(self) -> dict[str, str]:
        return {ARM: "test arm: its end effector is the grasp point between the fingers, x along the fingers, y the "
                     "way they close; the fingers open up to 8.8 cm apart, and closed on nothing read 0.185"}

    def cameras(self) -> dict[str, str]:
        return {HEAD: "fixed, above and in front of the table",
                WRIST: f"on the wrist of {ARM}, looking along the fingers"}

    def actions(self) -> dict[str, ActionSpec]:
        return dict(ACTIONS)

    def gripper(self, arm: str) -> list[GripperPart]:
        parts = []
        for name, centre, half, opening in PARTS:
            mesh = self.folder / f"{name}.stl"
            if not mesh.exists():
                trimesh.creation.box(extents=2 * np.asarray(half)).export(mesh)
            parts.append(GripperPart(mesh, (*centre, 1.0, 0.0, 0.0, 0.0), opening))
        return parts

    def manifest(self) -> Manifest:
        body = {"arms": [ARM], "cameras": [HEAD, WRIST], "extra": ["instruction"]}
        return Manifest.from_json({"bodies": {"solo": body}})

    def tick_seconds(self) -> float:
        return 0.04

    # -- one snapshot ----------------------------------------------------------------

    def get_joint_positions(self, arm: str) -> list[float]:
        return [0.0] * 6

    def get_ee_pose(self, arm: str) -> list[float]:
        return matrix_pose(self.ee)

    def get_gripper(self, arm: str) -> float:
        return self.reading

    def get_images(self) -> dict[str, np.ndarray]:
        return self._render()[1]

    def get_depths(self) -> dict[str, np.ndarray]:
        return self._render()[2]

    def get_intrinsics(self, camera: str) -> np.ndarray:
        return INTRINSICS

    def get_extrinsics(self, camera: str) -> np.ndarray:
        return HEAD_EXTRINSICS if camera == HEAD else self.ee @ WRIST_MOUNT

    def get_extra(self) -> dict[str, Any]:
        return {"instruction": "pick up the red block"}

    def get_score(self) -> float:
        return 0.0

    def is_success(self) -> bool:
        return False

    def get_steps(self) -> int:
        return self.steps

    def get_step_limit(self) -> int | None:
        return None

    def get_end_reason(self) -> EndReason | None:
        return None

    # -- execution ---------------------------------------------------------------------

    def execute_action(self, actions: dict[str, dict[str, Any]]) -> dict[str, str]:
        action = actions[ARM]
        plan = self.plans.get(ARM)
        if plan is None or plan["id"] != action["id"]:
            plan = self.plans[ARM] = self._plan(action)
        start = self.ee.copy()
        self.ee = plan["poses"][plan["done"]]
        if self.held is not None:
            self.block = (self.ee @ [*self.held, 1.0])[:3]
        self._close_to(plan["readings"][plan["done"]])
        plan["done"] += 1
        self.steps += 1
        if plan["done"] < len(plan["poses"]):
            return {}
        del self.plans[ARM]
        if self.held is None:
            self._push(start)
        return {ARM: {"move_ee": "Moved.", "set_gripper": "Gripper set.", "stay": "Stayed."}[action["action_type"]]}

    def _plan(self, action: dict[str, Any]) -> dict[str, Any]:
        """The end effector's pose and the gripper's command for each tick of an action."""
        parameters = action["parameters"]
        goal = pose_matrix(parameters["pose"]) if action["action_type"] == "move_ee" else self.ee.copy()
        reading = parameters.get("gripper", self.reading if action["action_type"] != "set_gripper" else 1.0)
        ticks = max(1, math.ceil(np.linalg.norm(goal[:3, 3] - self.ee[:3, 3]) / STEP),
                    math.ceil(abs(reading - self.reading) / GRIPPER_STEP))
        poses = []
        for tick in range(1, ticks + 1):
            pose = goal.copy()
            pose[:3, 3] = self.ee[:3, 3] + (goal[:3, 3] - self.ee[:3, 3]) * tick / ticks
            poses.append(pose)
        readings = [self.reading + (reading - self.reading) * tick / ticks for tick in range(1, ticks + 1)]
        return {"id": action["id"], "poses": poses, "readings": readings, "done": 0}

    def _close_to(self, command: float) -> None:
        """Set the fingers to `command`: they stop where they meet, or on the block between them, which they then
        hold; opening lets the block go, onto the table."""
        local = (np.linalg.inv(self.ee) @ [*self.block, 1.0])[:3]
        # The block's width between the fingers, and whether it lies between them, along and across them.
        across = float(np.abs(self.ee[:3, 1]) @ BLOCK_HALF) * 2
        between = abs(local[0]) < 0.03 and abs(local[2]) < 0.03 and abs(local[1]) < 0.02
        stop = (across - FINGER_GAP[0]) / FINGER_GAP[1] if between else MET
        if command < self.reading and between and command < stop:
            self.reading = stop
            self.held = local
            return
        if command > self.reading and self.held is not None:
            self.held = None
            self.block[2] = BLOCK_HALF[2]
        self.reading = max(command, MET)

    def _push(self, start: np.ndarray) -> None:
        """Push the block out of the fingers' way when a move ends with them inside it, along the move."""
        local = np.linalg.inv(self.ee)[:3] @ [*self.block, 1.0]
        inside = np.all(np.abs(self.ee[:3, 3] - self.block) < BLOCK_HALF + [0.01, 0.01, 0.0])
        flat = self.ee[:3, 3] - start[:3, 3]
        flat[2] = 0
        # Fingers open wider than the block, around it, take it between them instead.
        around = abs(local[1]) < 0.02 and FINGER_GAP[0] + FINGER_GAP[1] * self.reading > 2 * BLOCK_HALF[0]
        if not inside or np.linalg.norm(flat) < 1e-6 or around:
            return
        direction = flat / np.linalg.norm(flat)
        self.block[:2] = self.ee[:3, 3][:2] + direction[:2] * (BLOCK_HALF[0] + 0.012)

    # -- scenes and lifecycle -----------------------------------------------------------

    def save_scene(self, path: Path) -> None:
        held = None if self.held is None else self.held.tolist()
        path.write_text(json.dumps({"ee": self.ee.tolist(), "reading": self.reading, "block": self.block.tolist(),
                                    "held": held, "steps": self.steps}))

    def load_scene(self, path: Path) -> None:
        scene = json.loads(path.read_text())
        self.ee, self.reading, self.block = np.array(scene["ee"]), scene["reading"], np.array(scene["block"])
        self.held = None if scene["held"] is None else np.array(scene["held"])
        self.steps = scene["steps"]

    def start(self) -> None:
        pass

    def close(self) -> None:
        pass

    def is_finished(self) -> bool:
        return self.finished

    # -- rendering ----------------------------------------------------------------------

    def _render(self) -> tuple[int, dict[str, np.ndarray], dict[str, np.ndarray]]:
        """Both cameras' images and depth images as the world stands, rendered once a tick."""
        if self._rendered is not None and self._rendered[0] == self.steps:
            return self._rendered
        images, depths = {}, {}
        for camera in (HEAD, WRIST):
            images[camera], depths[camera] = _cast(self.get_extrinsics(camera), self._boxes())
        self._rendered = (self.steps, images, depths)
        return self._rendered

    def _boxes(self) -> list[tuple[np.ndarray, np.ndarray, tuple[int, int, int]]]:
        """Every box of the scene but the table: its pose (4×4), half sizes and colour."""
        block = np.eye(4)
        block[:3, 3] = self.block
        boxes = [(block, BLOCK_HALF, _BLOCK)]
        for _, centre, half, opening in PARTS:
            part = np.eye(4)
            part[:3, 3] = np.asarray(centre) + np.asarray(opening) * self.reading
            boxes.append((self.ee @ part, np.asarray(half), _GRIPPER))
        return boxes


def _cast(
    extrinsics: np.ndarray, boxes: list[tuple[np.ndarray, np.ndarray, tuple[int, int, int]]]
) -> tuple[np.ndarray, np.ndarray]:
    """A camera's image and depth image: a ray through every pixel, to the nearest of the table and `boxes`."""
    rows, columns = np.indices((HEIGHT, WIDTH))
    # Each pixel's ray, in the camera's frame with z = 1, so that a hit's ray parameter is its depth.
    rays = np.stack(((columns - INTRINSICS[0, 2]) / INTRINSICS[0, 0], (rows - INTRINSICS[1, 2]) / INTRINSICS[1, 1],
                     np.ones((HEIGHT, WIDTH))), axis=-1).reshape(-1, 3)
    origin, directions = extrinsics[:3, 3], rays @ extrinsics[:3, :3].T
    depth = np.full(len(rays), np.inf)
    colour = np.tile(np.array(_SKY, float), (len(rays), 1))
    with np.errstate(divide="ignore", invalid="ignore"):
        table = np.where(directions[:, 2] < 0, -origin[2] / directions[:, 2], np.inf)
    hit = (table > 0) & (table < depth)
    depth[hit] = table[hit]
    # A faint checker on the table, so that its images are not flat.
    points = origin + directions * depth[:, None]
    checker = (np.floor(points[:, 0] / 0.05) + np.floor(points[:, 1] / 0.05)) % 2
    colour[hit] = np.array(_TABLE, float) - 12 * checker[hit, None]
    for pose, half, tint in boxes:
        to_box = np.linalg.inv(pose)
        start = to_box[:3, :3] @ origin + to_box[:3, 3]
        way = directions @ to_box[:3, :3].T
        with np.errstate(divide="ignore", invalid="ignore"):
            near = (-half - start) / way
            far = (half - start) / way
        enter = np.nanmax(np.minimum(near, far), axis=1)
        leave = np.nanmin(np.maximum(near, far), axis=1)
        hit = (enter <= leave) & (enter > 0) & (enter < depth)
        depth[hit] = enter[hit]
        colour[hit] = tint
    depth[~np.isfinite(depth)] = np.nan
    return colour.reshape(HEIGHT, WIDTH, 3).astype(np.uint8), depth.reshape(HEIGHT, WIDTH).astype(np.float32)
