"""`RoboDojoDriver`: RoboDojo's dual ARX X5 tasks (Isaac Sim 5.1) behind the robot files.

The driver builds RoboDojo's own evaluation environment for one task, the way its
`src/eval_client/main.py` does, without the policy server: actions come from the nodes, one
`take_action` per tick. RoboDojo itself is not changed.

The config names the task and one of its evaluation layouts ("task", "layout_id"); `start()` builds that
layout. A saved scene is JSON, {"task", "layout_id", "state"}: "state" is what is needed to come back to
the same moment (objects, robots, the last command of each arm, the step count). What the driver cannot
bring back yet is listed in "not_restored".

What the arms, cameras and action types are is written once, in ARMS, CAMERAS and ACTIONS below; the
simulation puts each body's share of them into the body's body.json. RoboDojo moves both arms in one
`take_action`, and an arm without an action keeps its last command.

An action that moves the arm follows a path of joints worked out when it starts, from the joints the arm measures:
`move_joints` a straight line; `move_ee`, `go_home` and the ego actions the path RoboDojo's cuRobo planner finds
around the table in joint space (`plan_joint`), to the joints a pose takes or to HOME; an action it finds none for
fails at once.
`set_gripper` and `stay` hold the joints at the arm's last command. Paths start where the arm is, not at its last
command: an arm stopped short by something in its way stands away from its last command, and a path from there
would go on pushing. The planner knows the arm up to its wrist camera, not the fingers or the other arm, and puts
the table 2.5 cm below the real one: a pose that takes the fingers into the table is planned all the same, and the
arm stops on the table. An ego action's pose is the end effector's measured one moved in its own frame: slid along
one of its axes, or turned about one through the grasp point.

The joints a pose takes are chosen here, not left to cuRobo's `plan_path`. Joints 1 to 5 of the X5 turn ±10 rad
(X5A.urdf), so a pose has solutions 2π apart, and on other branches of the arm, and `plan_path` picks among its IK
seeds by its own cost, not by nearness to the start: replaying 1978 recorded moves, 7 of its paths turned more
than π, one 9.4 rad for a 15° turn; and for a gripper pointing sideways, towards the other arm, it swung the base
half round, to the arm's other side (2026-12-02: 3 of 3 plans, and 2 of 3, for the two moves that did so in a run),
from where the poses around stopped finding paths. So a move asks cuRobo's IK for every seed's solution
(IK_SEEDS), solving again, IK_TRIES times at most, while none keeps the base within MAX_BASE_TURN; brings each
turning joint to its 2π-equivalent nearest the start, takes the solution whose largest joint change is the
smallest, and plans to it with `plan_joint`. When IK finds no solution at all, `plan_path`, which solves the pose
less strictly, is tried instead. A goal that turns the base more than MAX_BASE_TURN, or any joint more than π (the
wrist rolled right round, the object in the fingers with it), is refused either way.
`go_home` goes to HOME brought the same way, the same pose (RoboDojo's back-to-origin check compares the end
effector, not the joints), with no limit on the base's turn: it is the way out of a pose the arm has wound into.

An action lasts as many ticks as its path needs. The joints' commands go along the path evenly by its travel,
the gripper's (when the action gives one) in a straight line from its last command, so that no joint's command
moves more than `max_joint_delta_per_tick` in one tick, nor the gripper's more than `max_gripper_delta_per_tick`:

    travel = the sum over the path's steps of max_i |q_i after - q_i before|
             (a straight line: max_i |target_i - start_i|)
    ticks = max(1, ceil(travel / max_joint_delta_per_tick),
                   ceil(|gripper target - gripper last| / max_gripper_delta_per_tick))

All of it ends on the same tick; what the action leaves alone keeps its last command. The gripper goes from its
last command rather than from what it measures: a gripper closed on an object measures it open by the object's
width, and a move that started there would loosen its hold first. The limits bound the commands, not the motion:
an action ends once its ticks have run, whether or not the arm got there. The fingers, though, follow their
command a few ticks behind (closing from fully open, they are halfway when the command gets there and stop two
ticks later; opening, they take seven more): an action that sets the gripper (`set_gripper`, or a move given a
gripper) goes on after its ticks, its last command held, until the fingers have stopped, at the opening or on what
is between them (the reading changing by less than FINGERS_STILL in a tick), FINGERS_WAIT ticks at most. What
comes after it starts with the fingers where they stay.

The gripper's reading is its command's scale, `gripper_scale` (-0.01 to 0.044 m of the finger joints): the
fingers meet at 0, the joints' lower limit, so a gripper closed on nothing reads 0.185, not 0; the command goes
on past that so that the fingers press on what is between them.

The end effector is the grasp point between the fingers, `gripper_bias` (RoboDojo's own robot config: 0.145 m
for the X5) out along the x axis of link6, the link RoboDojo reports and plans for. The gripper's shape is read
off the X5's URDF: link6 and the two fingers its prismatic joints slide, each joint at the value an opening
commands on `gripper_scale`, as RoboDojo's own gripper control sets it. Every camera measures depth
too, which arx_x5 leaves off and `start()` turns on in the config it loads.
`take_action` only steps the physics; `get_obs()` renders the cameras, once for all that is read at one tick:
a snapshot's images and depth images, and the frame of the simulation's videos. RoboDojo places a camera as
USD does; `get_extrinsics` gives OpenCV's frame, the one its intrinsics are written in.

The episode is RoboDojo's own, read as its last `take_action` left it: every `take_action` ends with
`is_episode_end()`, which checks the task and settles `end_flag`, `success` and the score; reading them settles
nothing. `success` starts true and turns false only when the episode fails or runs out of steps, so it means
success only once `end_flag` is set. The score is the reward manager's, 0 to 100 (stack_bowls_random: 15 once
two bowls stand stacked with the grippers open, 100 on success); a task that registers no score has 0
throughout. A scene brought back does not bring the score back (RoboDojo keeps its checks inside the task): it
starts again from 0. The step limit is the task's own (stack_bowls_random: 800) unless the config sets
`step_lim`.
"""

from __future__ import annotations

import argparse
import importlib
import json
import logging
import math
import os
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import numpy as np

from robot.base.errors import RobotError
from robot.base.protocol.frames import matrix_pose, pose_to_body, pose_to_world
from robot.base.protocol.manifest import Manifest
from robot.base.protocol.snapshots import EndReason
from robot.base.simulation.driver import ActionSpec, GripperPart, RobotDriver, SceneChoice

logger = logging.getLogger(__name__)

ROBODOJO_ROOT = Path(__file__).resolve().parents[2] / "third_party" / "RoboDojo"
# Who owns which arm and camera and may send which action types: written by hand, next to this file.
MANIFEST_PATH = Path(__file__).with_name("manifest.json")
# The knobs of the robot layer for this environment, and the defaults of the arguments below.
CONFIG_PATH = Path(__file__).with_name("config.json")
# Kit extensions RoboDojo's scripts/eval_policy.sh enables.
KIT_EXTENSIONS = ("isaacsim.replicator.behavior", "isaacsim.sensors.camera")
# RoboDojo's camera frame (USD's: x right, y up, looking along -z) to OpenCV's (x right, y down, z forward).
USD_TO_OPENCV = np.diag([1.0, -1.0, -1.0, 1.0])

# One tick is one take_action, 0.04 s of simulated time.
TICK = 0.04
# How much the gripper's reading may change in one tick with its fingers stopped, and how many ticks at most an
# action that sets the gripper goes on after its path, for them to stop.
FINGERS_STILL = 0.01
FINGERS_WAIT = 25
# The joints every arm starts a task in: ARX X5's initial state in RoboDojo (env/robot_manager/robot_config/x5.py),
# the same in every task and layout.
HOME = [0.0] * 6
# How many of the joints, from the first, turn ±JOINT_LIMIT rad (X5A.urdf): one of them at q and at q ± 2π puts the
# arm in the same pose. Joint 6 turns ±3.14.
TURNING_JOINTS = 5
JOINT_LIMIT = 10.0
# How many IK solutions one solve gives (RoboDojo's IK solver runs 32 seeds), how many solves a move tries at most
# before its goal is chosen among all their solutions, and the most the base, joint 1, may turn on a move: a turn
# larger than this swings the arm round to its other side.
IK_SEEDS = 32
IK_TRIES = 3
MAX_BASE_TURN = math.radians(120)

# What each arm, camera and action type is: the words body.json carries.
ARM = (
    "ARX X5 arm of a RoboDojo dual-arm robot (Isaac Sim): 6 joints, parallel gripper; joint speed limit 5 rad/s. "
    "Its end effector is the grasp point between the fingers, about 1.3 cm behind their tips: the x axis of its "
    "pose points out from the wrist through the fingers, the y axis is the direction the fingers close along, "
    "z = x × y. The fingers open up to about 8.8 cm apart. The gripper reads 1 fully open; closed on nothing it "
    "reads about 0.19, not 0 (its command goes on past where the fingers meet, so that they press on what is "
    "between them); closed on something it reads more, the fingers about (10.8 × reading - 2) cm apart."
)
ARMS = {"left_arm": ARM, "right_arm": ARM}
WRIST_CAMERA = (
    "above its gripper, looking along the fingers: the image's left is the gripper's own left, its top roughly the "
    "gripper's own up"
)
CAMERAS = {
    "cam_head": "fixed, above and behind the table",
    "cam_left_wrist": f"on the wrist of left_arm, {WRIST_CAMERA}",
    "cam_right_wrist": f"on the wrist of right_arm, {WRIST_CAMERA}",
}
# The ego actions, each by its parameter, the axis of the end effector's own frame it goes along or turns about
# (0 x, 1 y, 2 z), which way (1 or -1), and what it does.
EGO = {
    "ego_move_forward": ("cm", 0, 1, "Moves the gripper forward, where its fingers point (+x)"),
    "ego_move_backward": ("cm", 0, -1, "Moves the gripper back, away from where its fingers point (-x)"),
    "ego_move_left": ("cm", 1, 1, "Moves the gripper to its own left (+y)"),
    "ego_move_right": ("cm", 1, -1, "Moves the gripper to its own right (-y)"),
    "ego_move_up": ("cm", 2, 1, "Moves the gripper to its own up (+z), the side its wrist camera is on"),
    "ego_move_down": ("cm", 2, -1, "Moves the gripper to its own down (-z)"),
    "ego_turn_left": ("degrees", 2, 1, "Turns the gripper about the grasp point, fingers to its own left (about +z)"),
    "ego_turn_right": ("degrees", 2, -1,
                       "Turns the gripper about the grasp point, fingers to its own right (about -z)"),
    "ego_tilt_up": ("degrees", 1, -1, "Tilts the gripper about the grasp point, fingers to its own up (about -y)"),
    "ego_tilt_down": ("degrees", 1, 1, "Tilts the gripper about the grasp point, fingers to its own down (about +y)"),
    "ego_twist_left": (
        "degrees", 0, -1,
        "Twists the gripper about where its fingers point, as a door handle turns: anticlockwise, seen from behind "
        "along the fingers (about -x)",
    ),
    "ego_twist_right": (
        "degrees", 0, 1,
        "Twists the gripper about where its fingers point, as a door handle turns: clockwise, seen from behind along "
        "the fingers (about +x)",
    ),
}
ACTIONS = {
    "move_joints": ActionSpec(
        "joints: 6 angles, rad; gripper: 0..1, optional, left out it keeps its last command. A straight line in "
        "joint space from where the arm is, not planned, so it goes around nothing; a larger move takes longer. It "
        "ends once the move has run, whether or not the arm got there, and with a gripper given, once the fingers "
        "have stopped too."
    ),
    "move_ee": ActionSpec(
        "pose: [x, y, z, qw, qx, qy, qz] of the end effector in this body's frame, metres; gripper: 0..1, optional, "
        "left out it keeps its last command. The arm goes there on a planned path, around the table but not around "
        "what stands on it; it fails at once when there is none: the pose is out of reach, the arm would hit the "
        "table, or it would have to swing round its base to get there. It ends once the move has run, whether or "
        "not the arm got there, and with a gripper given, once the fingers have stopped too.",
        poses=("pose",),
    ),
    "go_home": ActionSpec(
        "No parameters. Takes the arm back to the pose it started the task in (all 6 joints at 0) on a path planned "
        "around the table; the gripper keeps its last command. On the way it goes around the table only. Use it "
        "once the whole task is done; between its steps only to get the arm out of a pose from which moves keep "
        "finding no path: every move takes time. Most RoboDojo tasks succeed only with both arms back near the "
        "pose they started in (within 15 cm along each axis and 20°)."
    ),
    "set_gripper": ActionSpec(
        "gripper: 0..1, 1 is fully open. From the last command to the opening given; it ends once the fingers have "
        "stopped, at that opening or on what is between them."
    ),
    "stay": ActionSpec("No parameters. Keeps the arm where it was last commanded, for one tick."),
    **{
        name: ActionSpec(" ".join((
            "The direction is the gripper's own, unrelated to the body's frame and the world's.",
            "cm: how many centimetres, above 0." if parameter == "cm" else "degrees: how many degrees, above 0.",
            does + ("; its orientation stays." if parameter == "cm" else "; the grasp point stays."),
            "It goes from the gripper's pose now; its path, and its failing, are move_ee's.",
        )))
        for name, (parameter, _, _, does) in EGO.items()
    },
}


class _NoPolicy:
    """Stands in for RoboDojo's policy-server client: the nodes decide, nothing is sent anywhere."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    def call(self, func_name: str | None = None, obs: Any = None, **kwargs: Any) -> Any:
        return None

    def close(self) -> None:
        pass


class RoboDojoDriver(RobotDriver):
    """RoboDojo: two ARX X5 arms in Isaac Sim 5.1, one task at a time.

    Configuration (the --config JSON):
        task                   RoboDojo task name, e.g. "stack_bowls"
        layout_id              the evaluation layout to start in, <task>_<layout_id>.json of the layout set, default 0
        env_cfg                RoboDojo env config under env_cfg/, default "arx_x5"
        device_id              GPU index, default 0
        layout_seed            evaluation layout set under Assets/Eval_Layout/RoboDojo/<env_cfg>/<seed>/, default 0
        step_lim               the episode's step limit; left out or null, the task's own (stack_bowls_random: 800)
        finish_on_episode_end  end the simulation when RoboDojo ends the episode (success, failure or step limit),
                               default true
        headless               default true
        max_joint_delta_per_tick    the most a joint's command moves in one tick, rad, default 0.034906585 (2°)
        max_gripper_delta_per_tick  the most the gripper's command moves in one tick, of its 0..1 opening, default 0.1

    Raises RobotError for a limit that is not a finite number above 0.
    """

    def __init__(
        self,
        task: str,
        layout_id: int = 0,
        env_cfg: str = "arx_x5",
        device_id: int = 0,
        layout_seed: int = 0,
        step_lim: int | None = None,
        finish_on_episode_end: bool = True,
        headless: bool = True,
        max_joint_delta_per_tick: float = 0.034906585,
        max_gripper_delta_per_tick: float = 0.1,
    ) -> None:
        for name, limit in (("max_joint_delta_per_tick", max_joint_delta_per_tick),
                            ("max_gripper_delta_per_tick", max_gripper_delta_per_tick)):
            if isinstance(limit, bool) or not isinstance(limit, (int, float)) or not math.isfinite(limit) or limit <= 0:
                raise RobotError(f"{name} must be a finite number above 0, got {limit!r}")
        self.task = task
        self.layout_id = int(layout_id)
        self.env_cfg_name = env_cfg
        self.device_id = int(device_id)
        self.layout_seed = int(layout_seed)
        self.step_lim = None if step_lim is None else int(step_lim)
        self.finish_on_episode_end = bool(finish_on_episode_end)
        self.headless = bool(headless)
        self.max_joint_delta_per_tick = float(max_joint_delta_per_tick)
        self.max_gripper_delta_per_tick = float(max_gripper_delta_per_tick)
        self.app = None
        self.env = None
        # Per arm: the action under way, {"id", "action_type", "joints", "gripper", "done"}: the joints' and the
        # gripper's command for each of its ticks, and how many ticks it has run.
        self._plans: dict[str, dict[str, Any]] = {}
        # Per arm: the last command, {"joints": [6], "gripper": 0..1}.
        self._last: dict[str, dict[str, Any]] = {}
        # The observation of the world as it stands, which get_images and get_depths share; None once the world has
        # moved and none has been taken since.
        self._observation: dict[str, Any] | None = None

    @classmethod
    def config_path(cls) -> Path:
        return CONFIG_PATH

    @classmethod
    def scenes(cls, env_cfg: str = "arx_x5", layout_seed: int = 0) -> list[SceneChoice]:
        """Every evaluation layout of every task: Assets/Eval_Layout/RoboDojo/<env_cfg>/<seed>/<task>_<n>.json."""
        folder = ROBODOJO_ROOT / "Assets" / "Eval_Layout" / "RoboDojo" / env_cfg / str(layout_seed)
        layouts = []
        for path in folder.glob("*.json") if folder.is_dir() else ():
            task, _, number = path.stem.rpartition("_")
            if task and number.isdigit():
                layouts.append((task, int(number)))
        return [
            SceneChoice(group=task, name=f"layout {number}",
                        config={"task": task, "layout_id": number, "env_cfg": env_cfg, "layout_seed": layout_seed})
            for task, number in sorted(layouts)
        ]

    # -- the robot ---------------------------------------------------------------

    def arms(self) -> dict[str, str]:
        return dict(ARMS)

    def cameras(self) -> dict[str, str]:
        # The cameras the environment has, each in CAMERAS' words: one missing there is a KeyError at start.
        return {name: CAMERAS[name] for name in self._env().camera_manager.camera_names[0]}

    def actions(self) -> dict[str, ActionSpec]:
        return dict(ACTIONS)

    def gripper(self, arm: str) -> list[GripperPart]:
        # Read off the arm's URDF as RoboDojo builds the arm from it: the end-effector link sits gripper_bias behind
        # the end effector along x; each gripper joint slides its finger along its axis, the base joint to the value
        # an opening commands on gripper_scale, the mimic joint as its multiplier and offset say.
        robot = self._robot(arm)
        urdf = Path(robot.urdf_path)
        root = ElementTree.parse(urdf).getroot()
        links = {link.get("name"): link for link in root.iter("link")}
        joints = {joint.get("name"): joint for joint in root.iter("joint")}
        low, high = robot.gripper_scale
        closed, travel = (low, high - low) if robot.gripper_move["sign"] == 1 else (high, low - high)
        mimic, multiplier, offset = robot.gripper_move["mimic"]
        # Each gripper joint's value at an opening of 0, and how much it changes up to an opening of 1.
        values = {robot.gripper_move["base"]: (closed, travel), mimic: (multiplier * closed + offset, multiplier * travel)}
        ee_link = np.eye(4)
        ee_link[0, 3] = -robot.gripper_bias
        placed = [(robot.ee_link_name, ee_link, np.zeros(3))]
        for name in robot.gripper_joints_name:
            joint = joints[name]
            frame = ee_link @ _urdf_origin(joint.find("origin"))
            axis = frame[:3, :3] @ np.array([float(value) for value in joint.find("axis").get("xyz").split()])
            start, span = values[name]
            frame[:3, 3] += axis * start
            placed.append((joint.find("child").get("link"), frame, axis * span))
        parts = []
        for link, frame, opening in placed:
            visual = links[link].find("visual")
            pose = matrix_pose(frame @ _urdf_origin(visual.find("origin")))
            mesh = urdf.parent / visual.find("geometry/mesh").get("filename")
            parts.append(GripperPart(mesh, tuple(pose), (float(opening[0]), float(opening[1]), float(opening[2]))))
        return parts

    def manifest(self) -> Manifest:
        return Manifest.read(MANIFEST_PATH)

    def tick_seconds(self) -> float:
        return TICK

    # -- lifecycle ---------------------------------------------------------------------

    def start(self) -> None:
        os.environ.setdefault("CUDA_VISIBLE_DEVICES", str(self.device_id))
        os.environ.setdefault("OMNI_KIT_ACCEPT_EULA", "YES")
        # Like RoboDojo's scripts/eval_policy.sh: its root first, then XPolicyLab (both have a `utils`).
        sys.path[:0] = [str(path) for path in (ROBODOJO_ROOT, ROBODOJO_ROOT / "XPolicyLab") if str(path) not in sys.path]
        # RoboDojo writes its videos and results under the working directory, as when it is run from its root.
        os.chdir(ROBODOJO_ROOT)

        from isaaclab.app import AppLauncher

        parser = argparse.ArgumentParser()
        AppLauncher.add_app_launcher_args(parser)
        argv = ["--enable_cameras", "--kit_args", " ".join(f"--enable {ext}" for ext in KIT_EXTENSIONS)]
        if self.headless:
            argv.append("--headless")
        args = parser.parse_args(argv)
        from env.camera_manager.capture.render_sync import add_zero_delay_kit_args

        add_zero_delay_kit_args(args)
        self.app = AppLauncher(args).app

        # Everything below needs the running app.
        from omegaconf import OmegaConf

        import src.eval_client.eval_env as eval_env
        from env.global_configs import BENCHMARK, ENV_CONFIG_PATH, ROOT_DIR
        from utils.load_file import load_yaml
        from utils.pipeline_utils import process_config, process_randomization

        eval_env.WsModelClient = _NoPolicy
        registry = importlib.import_module(f"task.{BENCHMARK}.task_registry")
        eval_cfg = load_yaml(os.path.join(ENV_CONFIG_PATH, self.env_cfg_name + ".yml"))
        eval_cfg.update(
            task_name=self.task, num_envs=1, device_id=self.device_id, eval_batch=False, policy_name="EMERGE",
            additional_info="emerge", seed=self.layout_seed, physx_monitor_enabled=False,
        )
        # Depth, in float32 metres, from a distance_to_image_plane annotator on every camera.
        eval_cfg["observation"]["vision"].update(depth=True, approximate_depth=False)
        sections = {
            part: load_yaml(os.path.join(ENV_CONFIG_PATH, part, eval_cfg["config"][part] + ".yml"))
            for part in ("sim", "scene", "camera", "robot")
        }
        for annotators in sections["camera"]["annotator"].values():
            annotators["distance_to_image_plane_capture"] = {"type": "distance_to_image_plane", "device": "cpu"}
        config = OmegaConf.create({
            **sections,
            "task_env": load_yaml(registry.task_config_path(os.path.join(ROOT_DIR, "task", BENCHMARK, "config"), self.task)),
            "eval_cfg": eval_cfg,
            "deploy_cfg": {"policy_name": "EMERGE", "port": 0, "host": "localhost", "protocol": "ws",
                           "policy_server_url": "ws://localhost:0"},
        })
        OmegaConf.update(config, "sim.scene.num_envs", 1, force_add=True)
        config = process_randomization(config)
        config, eval_num = process_config(config, task_name=self.task)
        config.eval_cfg["eval_num"] = eval_num
        OmegaConf.update(config, "camera.default_frequency", eval_cfg["observation"].get("collect_freq", 0), force_add=True)
        config.sim.seed = [0]
        env = self.env = eval_env.create_eval_env(config, self.app)
        # The task set its own limit when it was built; RoboDojo checks the steps against env.step_lim.
        if self.step_lim is not None:
            env.step_lim = self.step_lim
        # RoboDojo would add every get_obs to an episode video of its own, under its eval_result/, which only its
        # run_eval finishes; the simulation keeps the videos (robot.base.simulation.recorder).
        env._stream_vision = lambda env_idx, frame: None
        layouts = env.seed_manager.seed_info
        if self.layout_id not in layouts:
            raise RobotError(f"task {self.task} has no evaluation layout {self.layout_id} (it has {len(layouts)})")
        env.reset(seed=[self.layout_id])
        # What run_eval() does first: register the task's success checks (and score), without which
        # RoboDojo counts an episode with no checks as already successful.
        env.run_reward()
        if hasattr(env, "get_score"):
            env.get_score()
        logger.info("RoboDojo task %s ready in layout %d of %d", self.task, self.layout_id, len(layouts))

    def close(self) -> None:
        env, app = self.env, self.app
        self.env = self.app = None
        if env is not None:
            try:
                env.close()
            except Exception:
                logger.exception("closing the RoboDojo environment failed")
        if app is not None:
            app.close()

    def is_finished(self) -> bool:
        return self.finish_on_episode_end and self.env is not None and bool(self.env.end_flag[0])

    # -- one observation ---------------------------------------------------------------

    def get_joint_positions(self, arm: str) -> list[float]:
        env = self._env()
        return [float(x) for x in env.robot_manager.get_joint(self._robot(arm), env_idx_list=[0])[0]]

    def get_ee_pose(self, arm: str) -> list[float]:
        robot = self._robot(arm)
        link6 = self._env().robot_manager.get_real_endpose(robot, env_idx_list=[0], is_relative=False)[0]
        return pose_to_world([float(x) for x in link6], [robot.gripper_bias, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0])

    def get_gripper(self, arm: str) -> float:
        robot = self._robot(arm)
        value = float(self._env().robot_manager.get_end_effector_real_val(robot, env_idx_list=[0])[0][0])
        return float(np.clip(_normalize_gripper(robot, value), 0.0, 1.0))

    def get_images(self) -> dict[str, np.ndarray]:
        return {name: np.asarray(data["color"])[..., :3] for name, data in self._observation_now()["vision"].items()}

    def get_depths(self) -> dict[str, np.ndarray]:
        return {name: np.asarray(data["depth"]) for name, data in self._observation_now()["vision"].items()}

    def get_intrinsics(self, camera: str) -> np.ndarray:
        manager = self._env().camera_manager
        return manager.get_camera_intrinsics(manager.camera_names[0].index(camera), 0)

    def get_extrinsics(self, camera: str) -> np.ndarray:
        manager = self._env().camera_manager
        return manager.get_camera_extrinsics(manager.camera_names[0].index(camera), 0) @ USD_TO_OPENCV

    def get_extra(self) -> dict[str, Any]:
        return {"instruction": self._env().obs_manager.instruction[0]}

    # -- the episode -------------------------------------------------------------------

    def get_score(self) -> float:
        # What `is_episode_end` worked out after the last take_action; 0 before the first, nothing checked yet. Not
        # `env.get_score()`: that is the task registering its score checks, done once in start().
        return float(self._env().reward_manager.get_score()[0])

    def is_success(self) -> bool:
        return self.get_end_reason() == "success"

    def get_steps(self) -> int:
        return int(self._env().take_action_cnt[0])

    def get_step_limit(self) -> int:
        return int(self._env().step_lim)

    def get_end_reason(self) -> EndReason | None:
        env = self._env()
        if not env.end_flag[0]:
            return None
        # `is_episode_end` checks for success first: an episode that succeeds on its last step succeeded.
        if env.success[0]:
            return "success"
        return "step_limit" if env.take_action_cnt[0] >= env.step_lim else "failure"

    # -- execution ---------------------------------------------------------------------

    def execute_action(self, actions: dict[str, dict[str, Any]]) -> dict[str, str]:
        env = self._env()
        results: dict[str, str] = {}
        for arm in list(self._plans):
            if arm not in actions:
                del self._plans[arm]
        for arm, action in actions.items():
            plan = self._plans.get(arm)
            if plan is None or plan["id"] != action["id"]:
                try:
                    self._plans[arm] = self._plan(arm, action)
                except _Refused as e:
                    self._plans.pop(arm, None)
                    results[arm] = f"Failed: {e}"
        command: dict[str, Any] = {}
        for arm in ARMS:
            target = self._last_command(arm)
            plan = self._plans.get(arm)
            if plan is not None:
                # Past the path's end, while the fingers come to a stop, its last command is held.
                done = min(plan["done"], len(plan["joints"]) - 1)
                target = {"joints": plan["joints"][done].tolist(), "gripper": float(plan["gripper"][done])}
                plan["done"] += 1
            self._last[arm] = target
            side = arm.split("_")[0]
            command[f"{side}_arm_joint_state"] = np.asarray(target["joints"], dtype=float)
            command[f"{side}_ee_joint_state"] = np.asarray([target["gripper"]], dtype=float)
        env.take_action(command)
        # The world has moved, and take_action does not render: the next reading takes a new get_obs, which does.
        self._observation = None
        for arm, plan in list(self._plans.items()):
            # An action that sets the gripper also waits for the fingers, which follow their command ticks behind.
            moving = False
            if plan["fingers"] is not None:
                reading = self.get_gripper(arm)
                moving = abs(reading - plan["fingers"]) >= FINGERS_STILL
                plan["fingers"] = reading
            ticks = len(plan["joints"])
            if plan["done"] < ticks or (moving and plan["done"] < ticks + FINGERS_WAIT):
                continue
            results[arm] = f"Ran {plan['action_type']} on {arm}."
            del self._plans[arm]
        return results

    def _plan(self, arm: str, action: dict[str, Any]) -> dict[str, Any]:
        # Only ACTIONS' types get here: the simulation fails any other before it reaches the driver.
        kind, parameters = action["action_type"], action.get("parameters") or {}
        last = self._last_command(arm)
        # A move starts where the arm is; set_gripper and stay hold the joints at the last command.
        here = self.get_joint_positions(arm)
        path = [last["joints"]]
        if kind == "move_joints":
            path = [here, _vector(parameters.get("joints"), 6, "joints")]
        elif kind == "move_ee":
            path = self._planned_path(arm, here, _vector(parameters.get("pose"), 7, "pose"))
        elif kind == "go_home":
            path = self._planned_path(arm, here, None)
        elif kind in EGO:
            parameter, axis, way, _ = EGO[kind]
            amount = parameters.get(parameter)
            if isinstance(amount, bool) or not isinstance(amount, (int, float)) or not 0 < amount < math.inf:
                raise _Refused(f"{parameter} must be a number above 0, got {amount!r}.")
            # The move in the end effector's own frame, as a pose: a slide along the axis, or a turn about it through
            # the grasp point.
            move = [0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0]
            if parameter == "cm":
                move[axis] = way * amount / 100
            else:
                half = way * math.radians(amount) / 2
                move[3], move[4 + axis] = math.cos(half), math.sin(half)
            path = self._planned_path(arm, here, pose_to_world(self.get_ee_pose(arm), move))
        gripper = last["gripper"]
        sets_gripper = kind == "set_gripper" or (kind in ("move_joints", "move_ee") and "gripper" in parameters)
        if sets_gripper:
            gripper = _fraction(parameters.get("gripper"), "gripper")
        path = np.asarray(path, dtype=float)
        # How far the joints' commands travel along the path: each step as far as the joint that moves most in it.
        travel = np.concatenate([[0.0], np.cumsum(np.abs(np.diff(path, axis=0)).max(axis=1))])
        ticks = max(
            1,
            math.ceil(travel[-1] / self.max_joint_delta_per_tick),
            math.ceil(abs(gripper - last["gripper"]) / self.max_gripper_delta_per_tick),
        )
        along = travel[-1] * np.arange(1, ticks + 1) / ticks
        logger.debug("%s: %s %s over %d ticks", arm, kind, action["id"], ticks)
        return {
            "id": action["id"],
            "action_type": kind,
            "joints": np.stack([np.interp(along, travel, path[:, joint]) for joint in range(path.shape[1])], axis=1),
            "gripper": np.linspace(last["gripper"], gripper, ticks + 1)[1:],
            "done": 0,
            # The gripper's reading after the last tick, for an action that sets it; None for one that does not.
            "fingers": self.get_gripper(arm) if sets_gripper else None,
        }

    def _planned_path(self, arm: str, start: list[float], pose: list[float] | None) -> np.ndarray:
        """The path, its joints a row per point, that RoboDojo's cuRobo planner finds in joint space from `start`
        around the table: to the joints nearest `start` that put the end effector at `pose` (world frame), or with no
        pose, back to HOME. Raises _Refused when it finds none.

        The goal's joints are chosen here, among every IK solution cuRobo finds, not by its `plan_path`, which is
        tried only when IK finds none (module docstring); a goal that would turn the base more than MAX_BASE_TURN, or
        any joint more than π, is refused. A straight line instead of the planned path would sweep the arm through
        anything, the table included.
        """
        env = self._env()
        robot = self._robot(arm)
        planner = env.robot_manager.planner[robot.robot_name]
        if pose is None:
            goal = _nearest(HOME, start)
        else:
            # RoboDojo's planner works in the arm's base frame, for link6, gripper_bias behind the grasp point.
            link6 = pose_to_world(pose, [-robot.gripper_bias, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0])
            relative = list(np.asarray(link6[:3]) - np.asarray(env.env_origins[0].cpu())) + link6[3:]
            target = pose_to_body(list(robot.entity_origin_pose), relative)
            goal_pose = planner._build_goal_pose(np.add(target[:3], planner.frame_bias), target[3:])
            found: list[list[float]] = []
            # Seeds differ from one solve to the next: another solve may find the branch the arm is on.
            for _ in range(IK_TRIES):
                solved = planner.ik_solver.solve_pose(
                    goal_tool_poses=goal_pose, current_state=planner._build_joint_state(start), return_seeds=IK_SEEDS
                )
                names = list(solved.js_solution.joint_names)
                columns = [names.index(name) for name in planner.active_joints_name]
                rows = solved.js_solution.position.detach().cpu().numpy().reshape(-1, len(names))[:, columns]
                found += [_nearest(row.tolist(), start)
                          for row, ok in zip(rows, solved.success.detach().cpu().numpy().reshape(-1)) if ok]
                if any(abs(joints[0] - start[0]) <= MAX_BASE_TURN for joints in found):
                    break
            planned = None
            if found:
                goal = min(found, key=lambda joints: np.abs(np.subtract(joints, start)).max())
            else:
                # cuRobo's own plan_path solves the pose less strictly than its IK solver.
                planned = planner.plan_path(start, relative, real_robot_pose=list(robot.entity_origin_pose))
                if planned["status"] != "Success":
                    raise _Refused("no path to that pose: it is out of reach, or the arm would hit the table.")
                goal = list(planned["position"][-1])
            turns = np.abs(np.subtract(goal, start))
            if turns[0] > MAX_BASE_TURN or turns.max() > math.pi:
                raise _Refused("no path to that pose without swinging the arm round its base or turning the wrist "
                               "right round: another direction, or a pose nearer the arm's front, may have one.")
            if planned is not None:
                return planned["position"]
        planned = planner.plan_joint(start, goal)
        if planned["status"] != "Success":
            raise _Refused("no path back to the starting pose that clears the table." if pose is None else
                           "no path to that pose: it is out of reach, or the arm would hit the table.")
        return planned["position"]

    def _last_command(self, arm: str) -> dict[str, Any]:
        if arm not in self._last:
            # Nothing commanded yet: hold the arm where it is.
            self._last[arm] = {"joints": self.get_joint_positions(arm), "gripper": self.get_gripper(arm)}
        return self._last[arm]

    # -- scenes --------------------------------------------------------------------------

    def load_scene(self, path: Path) -> None:
        # start() has built the layout of the config; a saved scene of it puts its state back over that.
        scene = json.loads(Path(path).read_text(encoding="utf-8"))
        if (scene.get("task"), scene.get("layout_id")) != (self.task, self.layout_id):
            raise RobotError(f"{path} is a scene of task {scene.get('task')!r} layout {scene.get('layout_id')!r}; "
                             f"this simulation runs task {self.task!r} layout {self.layout_id}")
        _restore(self._env(), scene["state"], self)
        self._observation = None

    def save_scene(self, path: Path) -> None:
        env = self._env()
        scene = {"task": self.task, "layout_id": self.layout_id, "state": _capture(env, self)}
        Path(path).write_text(json.dumps(scene), encoding="utf-8")

    # -- internals ---------------------------------------------------------------------------

    def _env(self):
        if self.env is None:
            raise RobotError("the RoboDojo environment is not running")
        return self.env

    def _robot(self, arm: str):
        if arm not in ARMS:
            raise RobotError(f"no arm {arm!r}")
        return self._env().robot_manager.get_robot_by_arm_name(arm)

    def _observation_now(self) -> dict[str, Any]:
        """The observation of the world as it stands: one `get_obs()` for all that is read at one tick."""
        if self._observation is None:
            self._observation = self._env().get_obs()
        return self._observation


class _Refused(Exception):
    """An action the driver will not start; it ends at once as failed."""


# -- scene state -------------------------------------------------------------------------------


def _capture(env, driver: RoboDojoDriver) -> dict[str, Any]:
    """What it takes to come back to this moment of the scene, JSON-ready."""
    robots = {}
    for index, robot in enumerate(env.robot_manager.robot_list):
        key = env.robot_manager.robot_key[index]
        robots[robot.arm_name] = {
            "joint_pos": key.data.joint_pos[0].tolist(),
            "joint_vel": key.data.joint_vel[0].tolist(),
        }
    objects: dict[str, Any] = {}
    not_restored: list[str] = ["the task's reward bookkeeping (RoboDojo keeps it inside the task)"]
    seen: set[int] = set()
    for name, obj in env.scene_manager.get_objects(env_ids=[0]).items():
        # RoboDojo lists rigid and dynamic objects in one collection under both names.
        if id(obj) in seen:
            continue
        seen.add(id(obj))
        kind = name.split("_")[1]
        if kind in ("rigid", "dynamic") and hasattr(obj, "get_linear_velocity"):
            position, orientation = obj.get_world_pose()
            objects[name] = {"pose": _list(position) + _list(orientation),
                             "linear_velocity": _list(obj.get_linear_velocity()),
                             "angular_velocity": _list(obj.get_angular_velocity())}
        elif kind == "articulation":
            position, orientation = obj.get_world_pose()
            objects[name] = {"pose": _list(position) + _list(orientation),
                             "joint_positions": _list(obj.get_joint_positions()),
                             "joint_velocities": _list(obj.get_joint_velocities())}
        elif kind == "geometry":
            position, orientation = obj.get_world_pose()
            objects[name] = {"pose": _list(position) + _list(orientation)}
        elif kind == "fluid":
            objects[name] = {"particles": _list(obj.get_particle_positions())}
        else:
            if name not in objects:
                not_restored.append(f"{name} ({type(obj).__name__})")
    return {
        "steps": int(env.take_action_cnt[0]),
        "success": bool(env.success[0]),
        "end_flag": bool(env.end_flag[0]),
        "robots": robots,
        "objects": objects,
        "last_command": deepcopy(driver._last),
        "not_restored": sorted(set(not_restored)),
    }


def _restore(env, state: dict[str, Any], driver: RoboDojoDriver) -> None:
    import torch

    for index, robot in enumerate(env.robot_manager.robot_list):
        saved = state["robots"].get(robot.arm_name)
        if saved is None:
            continue
        key = env.robot_manager.robot_key[index]
        position = torch.tensor([saved["joint_pos"]], dtype=torch.float32, device=key.data.joint_pos.device)
        velocity = torch.tensor([saved["joint_vel"]], dtype=torch.float32, device=key.data.joint_pos.device)
        key.write_joint_state_to_sim(position, velocity)
        key.set_joint_position_target(position)
    objects = env.scene_manager.get_objects(env_ids=[0])
    for name, saved in state["objects"].items():
        obj = objects.get(name)
        if obj is None:
            logger.warning("scene object %s is gone; it stays where the layout put it", name)
            continue
        if "particles" in saved:
            obj.set_particle_positions(np.asarray(saved["particles"]))
            continue
        # Isaac Sim's prims take tensors on the device they report theirs on.
        current, _ = obj.get_world_pose()

        def tensor(values: list[float]):
            return torch.tensor(values, dtype=torch.float32, device=getattr(current, "device", "cpu"))

        pose = saved["pose"]
        obj.set_world_pose(position=tensor(pose[:3]), orientation=tensor(pose[3:]))
        if "linear_velocity" in saved:
            obj.set_linear_velocity(tensor(saved["linear_velocity"]))
            obj.set_angular_velocity(tensor(saved["angular_velocity"]))
        if "joint_positions" in saved:
            obj.set_joint_positions(tensor(saved["joint_positions"]))
            obj.set_joint_velocities(tensor(saved["joint_velocities"]))
    env.take_action_cnt[0] = int(state["steps"])
    # An episode the task ended by succeeding stays ended; one that ran out of steps goes on if the step
    # limit now leaves room (it may have been raised since). `success` as RoboDojo keeps it: true while the
    # episode goes on or once it succeeded, false once it ended otherwise.
    succeeded = bool(state["end_flag"]) and bool(state["success"])
    out_of_steps = env.take_action_cnt[0] >= env.step_lim
    env.success[0] = succeeded or not out_of_steps
    env.end_flag[0] = succeeded or out_of_steps
    driver._last = {arm: dict(command) for arm, command in state.get("last_command", {}).items()}
    env.sim_step(render=True)


# -- helpers -----------------------------------------------------------------------------------


def _urdf_origin(origin: ElementTree.Element | None) -> np.ndarray:
    """The 4x4 matrix of a URDF <origin>: its xyz, and its rpy as turns about the fixed x, y and z axes in that
    order; the identity for none."""
    matrix = np.eye(4)
    if origin is None:
        return matrix
    roll, pitch, yaw = (float(value) for value in origin.get("rpy", "0 0 0").split())
    about_x = np.array([[1, 0, 0], [0, math.cos(roll), -math.sin(roll)], [0, math.sin(roll), math.cos(roll)]])
    about_y = np.array([[math.cos(pitch), 0, math.sin(pitch)], [0, 1, 0], [-math.sin(pitch), 0, math.cos(pitch)]])
    about_z = np.array([[math.cos(yaw), -math.sin(yaw), 0], [math.sin(yaw), math.cos(yaw), 0], [0, 0, 1]])
    matrix[:3, :3] = about_z @ about_y @ about_x
    matrix[:3, 3] = [float(value) for value in origin.get("xyz", "0 0 0").split()]
    return matrix


def _normalize_gripper(robot, value: float) -> float:
    low, high = robot.gripper_scale
    opening = (value - low) / (high - low)
    return opening if robot.gripper_move["sign"] == 1 else 1.0 - opening


def _list(value: Any) -> list[float]:
    if hasattr(value, "detach"):
        value = value.detach().cpu().numpy()
    return [float(x) for x in np.asarray(value).reshape(-1)]


def _vector(value: Any, size: int, what: str) -> list[float]:
    try:
        array = np.asarray(value, dtype=float)
    except (TypeError, ValueError):
        raise _Refused(f"{what} must be {size} numbers, got {value!r}.") from None
    if array.shape != (size,) or not np.isfinite(array).all():
        raise _Refused(f"{what} must be {size} finite numbers, got {value!r}.")
    return array.tolist()


def _fraction(value: Any, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0.0 <= value <= 1.0:
        raise _Refused(f"{what} must be a number from 0 to 1, got {value!r}.")
    return float(value)


def _nearest(joints: list[float], start: list[float]) -> list[float]:
    """`joints` in the same pose, each turning joint at its 2π-equivalent nearest `start`, within ±JOINT_LIMIT."""
    out = [float(x) for x in joints]
    for i in range(TURNING_JOINTS):
        q = start[i] + math.remainder(out[i] - start[i], 2 * math.pi)
        out[i] = q - math.copysign(2 * math.pi, q) if abs(q) > JOINT_LIMIT else q
    return out
