"""Versioned robot action programs: storage, static checks, dry-run validation and live execution.

Programs live in the conversation folder under `programs/<name>/v<version>.py`, paired with a small JSON
metadata record `v<version>.json` holding the program's parameter signature, summary, source digest and
latest dry-run report. Versions are positive integers, numbered sequentially from 1 and never overwritten,
so every program delivered or run stays reproducible and later nodes in the same conversation can reuse or
iterate on it.

Every program defines `async def run(robot, ...)` and acts on the robot solely through the `ProgramRobot`
interface handed to it, along with NumPy, `math`, and the robot layer's frame transforms (`pose_matrix`,
`matrix_pose`, `pose_to_body`, `pose_to_world`). It calls no model and touches no files directly.

    `check_program`      AST and signature checks before saving or running: syntax, allowed imports,
                         required `async def run(robot, ...)`, awaited `robot.send_action`, and control-flow
                         warnings.
    `dry_run_program`    Runs the program against `DryRunRobot`: reads the real current snapshot, validates
                         every action against `body.json`, simulates arm motion and depth-grounded gripper
                         contact without writing `action.json`, and returns the planned action trace.
    `execute_program`    Runs the program inside a `robot_agent` process against `LiveProgramRobot`, which
                         sends actions as that node, waits cooperatively while honouring pause/stop, and
                         returns structured step records, metrics, stdout and selected images.

Nothing here imports `emerge.runtime` or `emerge.storage`: nodes load this module in their own processes.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import hashlib
import inspect
import io
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from robot import RobotClient, RobotError, body_names
from robot.base.protocol.actions import UNFINISHED
from robot.base.protocol.frames import matrix_pose, pose_matrix, pose_to_body, pose_to_world

from emerge.exceptions import NodeError, StopRequested
from emerge.graph.node import NodeContext
from emerge.nodes.grasp_preview.gripper import Gripper
from emerge.tools_library import DECIMALS, rounded
from emerge.tools_library.files import relative_path, resolve_path

# Valid program names: lowercase letters, digits and underscores, starting with a letter.
PROGRAM_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
# Polling interval while live execution waits for an action to finish, seconds.
ACTION_POLL = 0.1
# Safety bounds for a dry run so a buggy loop never stalls a coding node.
MAX_DRY_RUN_STEPS = 40
DRY_RUN_TIMEOUT = 15.0
# RoboDojo's nominal closed-on-nothing gripper reading and linear width-to-reading mapping.
_CLOSED_ON_NOTHING = 0.19
_GRASP_RADIUS = 0.035
_CONTACT_POINTS = 3
# Modules a robot action program may import; network, model, process and storage libraries stay off limits.
ALLOWED_IMPORTS = frozenset({
    "collections",
    "dataclasses",
    "functools",
    "itertools",
    "json",
    "math",
    "numpy",
    "statistics",
    "typing",
})
# Built-ins blocked in AST checks so programs cannot bypass the `ProgramRobot` boundary.
FORBIDDEN_CALLS = frozenset({"__import__", "breakpoint", "compile", "eval", "exec", "input", "open"})
# Ego action kinematics in the end-effector frame: action -> (parameter key, axis index, direction sign, is_rotation).
EGO_ACTIONS: dict[str, tuple[str, int, int, bool]] = {
    "ego_move_forward": ("cm", 0, 1, False),
    "ego_move_backward": ("cm", 0, -1, False),
    "ego_move_left": ("cm", 1, 1, False),
    "ego_move_right": ("cm", 1, -1, False),
    "ego_move_up": ("cm", 2, 1, False),
    "ego_move_down": ("cm", 2, -1, False),
    "ego_turn_left": ("degrees", 2, 1, True),
    "ego_turn_right": ("degrees", 2, -1, True),
    "ego_tilt_up": ("degrees", 1, -1, True),
    "ego_tilt_down": ("degrees", 1, 1, True),
    "ego_twist_left": ("degrees", 0, -1, True),
    "ego_twist_right": ("degrees", 0, 1, True),
}
# Keys whose presence in a program indicates it checks feedback after acting.
_FEEDBACK_KEYS = frozenset({"actions", "arms", "ee_pose", "gripper", "result", "status"})
# Synthetic package name for loaded program modules.
_PROGRAM_PACKAGE = "emerge_robot_programs"


# -- data models ---------------------------------------------------------------------------


class ProgramParam(BaseModel):
    """One parameter of a program's `run(robot, ...)` entry point."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    annotation: str | None = None
    required: bool = True
    default: Any = None


class ProgramCheck(BaseModel):
    """Static inspection result for a program's source code."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ok: bool
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    params: list[ProgramParam] = Field(default_factory=list)


class ProgramResult(BaseModel):
    """Structured return value of a robot action program."""

    model_config = ConfigDict(extra="forbid")

    ok: bool
    reason: str = ""
    metrics: dict[str, Any] = Field(default_factory=dict)
    images: list[str] = Field(default_factory=list)


class PlannedAction(BaseModel):
    """One action recorded during a dry run, with its simulated kinematics and checks."""

    model_config = ConfigDict(extra="forbid")

    step: int
    body: str
    arm: str
    action_type: str
    parameters: dict[str, Any]
    start_ee_pose: list[float] | None = None
    target_ee_pose: list[float] | None = None
    gripper_before: float | None = None
    gripper_after: float | None = None
    move_distance_cm: float | None = None
    rotation_deg: float | None = None
    contact_points: int | None = None
    warnings: list[str] = Field(default_factory=list)


class ExecutedStep(BaseModel):
    """One action executed on the real robot during a live `run_program` call."""

    model_config = ConfigDict(extra="forbid")

    step: int
    body: str
    arm: str
    action_type: str
    parameters: dict[str, Any]
    status: str
    result: str
    ee_pose_after: list[float] | None = None
    gripper_after: float | None = None


class DryRunReport(BaseModel):
    """The complete result of dry-running one program version on the current snapshot."""

    model_config = ConfigDict(extra="forbid")

    program: str
    version: int
    ok: bool
    reason: str
    body: str
    arm: str
    params: dict[str, Any] = Field(default_factory=dict)
    metrics: dict[str, Any] = Field(default_factory=dict)
    planned_actions: list[PlannedAction] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    stdout: list[str] = Field(default_factory=list)
    preview_image: str | None = None
    initial_ee_pose: list[float] | None = None
    final_ee_pose: list[float] | None = None
    final_gripper: float | None = None


class ProgramMeta(BaseModel):
    """Metadata stored beside one immutable version of a program."""

    model_config = ConfigDict(extra="forbid")

    name: str
    version: int
    summary: str
    sha256: str
    params: list[ProgramParam] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    dry_run: DryRunReport | None = None


class ExecutionReport(BaseModel):
    """The complete result of running one program version on the robot."""

    model_config = ConfigDict(extra="forbid")

    program: str
    version: int
    ok: bool
    reason: str
    params: dict[str, Any] = Field(default_factory=dict)
    metrics: dict[str, Any] = Field(default_factory=dict)
    steps: list[ExecutedStep] = Field(default_factory=list)
    stdout: list[str] = Field(default_factory=list)
    arms: dict[str, dict[str, Any]] = Field(default_factory=dict)
    images: list[str] = Field(default_factory=list)


# -- storage layout ------------------------------------------------------------------------


def programs_dir(session_dir: Path) -> Path:
    """The conversation folder's directory holding all saved robot action programs."""
    return session_dir / "programs"


def program_path(session_dir: Path, name: str, version: int) -> Path:
    """The Python source file `programs/<name>/v<version>.py`."""
    _validate_program_name(name)
    if version < 1:
        raise ValueError(f"program version must be >= 1, got {version}")
    return programs_dir(session_dir) / name / f"v{version}.py"


def program_meta_path(session_dir: Path, name: str, version: int) -> Path:
    """The metadata sidecar `programs/<name>/v<version>.json`."""
    return program_path(session_dir, name, version).with_suffix(".json")


def list_program_names(session_dir: Path) -> list[str]:
    """Every saved program name in the conversation, sorted alphabetically."""
    root = programs_dir(session_dir)
    if not root.is_dir():
        return []
    return sorted(
        folder.name
        for folder in root.iterdir()
        if folder.is_dir() and PROGRAM_NAME.match(folder.name) and list_program_versions(session_dir, folder.name)
    )


def list_program_versions(session_dir: Path, name: str) -> list[int]:
    """Every saved version number of `name`, oldest first."""
    _validate_program_name(name)
    folder = programs_dir(session_dir) / name
    if not folder.is_dir():
        return []
    versions = [
        int(path.stem[1:])
        for path in folder.glob("v*.py")
        if path.stem.startswith("v") and path.stem[1:].isdigit() and int(path.stem[1:]) >= 1
    ]
    return sorted(versions)


def latest_program_version(session_dir: Path, name: str) -> int | None:
    """The newest version number of `name`, or None when no version exists."""
    versions = list_program_versions(session_dir, name)
    return versions[-1] if versions else None


def save_program(
    session_dir: Path, name: str, source: str, summary: str
) -> tuple[ProgramMeta, ProgramCheck, Path]:
    """Statically inspect `source` and save it as the next immutable version of `name`.

    Raises ValueError when `name` is invalid or `source` fails static checks.
    """
    _validate_program_name(name)
    check = check_program(source)
    if not check.ok:
        raise ValueError("program failed static checks:\n- " + "\n- ".join(check.errors))
    existing = list_program_versions(session_dir, name)
    version = (existing[-1] if existing else 0) + 1
    path = program_path(session_dir, name, version)
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = source if source.endswith("\n") else source + "\n"
    path.write_text(normalized, encoding="utf-8")
    meta = ProgramMeta(
        name=name,
        version=version,
        summary=summary.strip(),
        sha256=hashlib.sha256(normalized.encode("utf-8")).hexdigest(),
        params=check.params,
        warnings=check.warnings,
    )
    _write_meta(session_dir, meta)
    return meta, check, path


def read_program_record(
    session_dir: Path, name: str, version: int | None = None
) -> tuple[ProgramMeta, str, Path]:
    """Read one saved program version's metadata, source text and file path.

    Uses the latest version when `version` is None. Raises FileNotFoundError when missing.
    """
    _validate_program_name(name)
    resolved_version = latest_program_version(session_dir, name) if version is None else version
    if resolved_version is None:
        available = list_program_names(session_dir)
        raise FileNotFoundError(f"no program {name!r}; available programs: {available}")
    path = program_path(session_dir, name, resolved_version)
    if not path.is_file():
        versions = list_program_versions(session_dir, name)
        raise FileNotFoundError(f"program {name!r} has no version v{resolved_version}; available versions: {versions}")
    source = path.read_text(encoding="utf-8")
    meta_file = program_meta_path(session_dir, name, resolved_version)
    if meta_file.is_file():
        meta = ProgramMeta.model_validate_json(meta_file.read_text(encoding="utf-8"))
    else:
        check = check_program(source)
        meta = ProgramMeta(
            name=name,
            version=resolved_version,
            summary="",
            sha256=hashlib.sha256(source.encode("utf-8")).hexdigest(),
            params=check.params,
            warnings=check.warnings,
        )
    return meta, source, path


def record_dry_run(session_dir: Path, report: DryRunReport) -> ProgramMeta:
    """Persist the latest `DryRunReport` into the version's metadata sidecar."""
    meta, _, _ = read_program_record(session_dir, report.program, report.version)
    updated = meta.model_copy(update={"dry_run": report})
    _write_meta(session_dir, updated)
    return updated


def program_catalog(session_dir: Path) -> list[dict[str, Any]]:
    """Summary of every program and its versions in the conversation, JSON-ready."""
    catalog: list[dict[str, Any]] = []
    for name in list_program_names(session_dir):
        versions_info = []
        for version in list_program_versions(session_dir, name):
            meta, _, path = read_program_record(session_dir, name, version)
            versions_info.append({
                "version": version,
                "path": relative_path(session_dir, path),
                "summary": meta.summary,
                "params": [param.model_dump() for param in meta.params],
                "dry_run_ok": None if meta.dry_run is None else meta.dry_run.ok,
                "dry_run_preview": None if meta.dry_run is None else meta.dry_run.preview_image,
            })
        catalog.append({"name": name, "latest_version": versions_info[-1]["version"], "versions": versions_info})
    return catalog


# -- static program checker ----------------------------------------------------------------


def check_program(source: str) -> ProgramCheck:
    """Inspect Python source for contract compliance, disallowed imports/calls and common robot-coding bugs."""
    errors: list[str] = []
    warnings: list[str] = []
    params: list[ProgramParam] = []
    if not source.strip():
        return ProgramCheck(ok=False, errors=["program source is empty"])
    try:
        tree = ast.parse(source)
    except SyntaxError as e:
        return ProgramCheck(ok=False, errors=[f"line {e.lineno}: syntax error: {e.msg}"])

    # Check imports and forbidden built-in calls anywhere in the module.
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top not in ALLOWED_IMPORTS:
                    errors.append(
                        f"line {node.lineno}: import {alias.name!r} is not allowed; "
                        f"allowed modules are {sorted(ALLOWED_IMPORTS)}"
                    )
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            top = module.split(".")[0]
            if node.level > 0 or (top not in ALLOWED_IMPORTS and module != "robot.base.protocol.frames"):
                errors.append(
                    f"line {node.lineno}: import from {module!r} is not allowed; "
                    "use the injected robot interface, np, math, and frame helpers"
                )
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in FORBIDDEN_CALLS:
            errors.append(f"line {node.lineno}: call to {node.func.id!r} is not allowed in robot programs")

    # Locate the top-level `run` entry point.
    run_node = next(
        (stmt for stmt in tree.body if isinstance(stmt, (ast.AsyncFunctionDef, ast.FunctionDef)) and stmt.name == "run"),
        None,
    )
    if run_node is None:
        errors.append("program must define a top-level `async def run(robot, ...)` entry point")
    else:
        if isinstance(run_node, ast.FunctionDef):
            errors.append(
                f"line {run_node.lineno}: `run` must be declared `async def run(robot, ...)` so `await "
                "robot.send_action(...)` can be awaited and cancelled on stop"
            )
        args = run_node.args
        all_positional = [*args.posonlyargs, *args.args]
        if not all_positional or all_positional[0].arg != "robot":
            errors.append(f"line {run_node.lineno}: first parameter of `run` must be `robot`")
        if args.vararg is not None or args.kwarg is not None:
            errors.append(f"line {run_node.lineno}: `run` must use named parameters, not *args or **kwargs")
        params = _extract_params(args)

    # Check that every `robot.send_action(...)` call is awaited.
    awaited_calls = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Await)}
    send_action_calls: list[ast.Call] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "send_action"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "robot"
        ):
            send_action_calls.append(node)
            if id(node) not in awaited_calls:
                errors.append(f"line {node.lineno}: `robot.send_action(...)` must be awaited")

    # Non-blocking control-flow and feedback warnings.
    if run_node is not None:
        has_return = any(isinstance(node, ast.Return) and node.value is not None for node in ast.walk(run_node))
        if not has_return:
            warnings.append("`run` has no return value; return ProgramResult(ok=..., reason=..., metrics=...) explicitly")
        if send_action_calls:
            str_constants = {
                node.value
                for node in ast.walk(tree)
                if isinstance(node, ast.Constant) and isinstance(node.value, str)
            }
            if not (str_constants & _FEEDBACK_KEYS):
                warnings.append(
                    "program calls `robot.send_action` without inspecting action status, ee_pose or gripper readings; "
                    "check each step's result and stop early on unexpected outcomes"
                )
        for node in ast.walk(run_node):
            if (
                isinstance(node, ast.While)
                and isinstance(node.test, ast.Constant)
                and node.test.value is True
                and not any(isinstance(child, (ast.Break, ast.Return)) for child in ast.walk(node))
            ):
                warnings.append(f"line {node.lineno}: `while True` loop has no break or return")

    return ProgramCheck(ok=not errors, errors=errors, warnings=warnings, params=params)


def _extract_params(args: ast.arguments) -> list[ProgramParam]:
    """Extract parameter specifications from `run(robot, ...)` excluding the leading `robot` argument."""
    positional = [*args.posonlyargs, *args.args]
    # Defaults align to the rightmost positional arguments.
    defaults: list[ast.expr | None] = [None] * (len(positional) - len(args.defaults)) + list(args.defaults)
    extracted: list[ProgramParam] = []
    for arg, default_node in list(zip(positional, defaults, strict=True))[1:]:
        extracted.append(_param_from_ast(arg, default_node))
    for arg, default_node in zip(args.kwonlyargs, args.kw_defaults, strict=True):
        extracted.append(_param_from_ast(arg, default_node))
    return extracted


def _param_from_ast(arg: ast.arg, default_node: ast.expr | None) -> ProgramParam:
    annotation = ast.unparse(arg.annotation) if arg.annotation is not None else None
    if default_node is None:
        return ProgramParam(name=arg.arg, annotation=annotation, required=True)
    try:
        default = ast.literal_eval(default_node)
    except (ValueError, SyntaxError):
        default = ast.unparse(default_node)
    return ProgramParam(name=arg.arg, annotation=annotation, required=False, default=default)


# -- program robot interfaces --------------------------------------------------------------


@dataclass(slots=True)
class _DepthSample:
    """Cached depth point cloud of one body snapshot, in the body's own frame, for dry-run contact checks."""

    points: np.ndarray


class DryRunRobot:
    """Robot interface for dry-running a program on the current snapshot without touching `action.json`.

    Reads the real body description, state, observations, depth and camera geometry. Actions are validated
    against `body.json`, kinematically simulated on local arm state copies, checked against measured depth
    points on gripper closing, and recorded into `planned_actions`.
    """

    def __init__(self, session_dir: Path, *, max_steps: int = MAX_DRY_RUN_STEPS) -> None:
        self.session_dir = session_dir.resolve()
        self.max_steps = max_steps
        self.planned_actions: list[PlannedAction] = []
        self.picked_images: list[str] = []
        self.logs: list[str] = []
        self.warnings: list[str] = []
        # Simulated per-body arm state, lazily initialized from real `state.json`.
        self._states: dict[str, dict[str, dict[str, Any]]] = {}
        self._held: set[tuple[str, str]] = set()
        self._last_actions: dict[tuple[str, str], dict[str, Any]] = {}
        self._depth_cache: dict[str, _DepthSample | None] = {}

    def list_bodies(self) -> list[str]:
        return body_names(self.session_dir)

    def read_body(self, body: str) -> dict[str, Any]:
        return RobotClient(self.session_dir, body).read_body()

    def read_state(self, body: str) -> dict[str, Any]:
        return {"arms": json.loads(json.dumps(self._arms_state(body)))}

    def read_observation(self, body: str) -> dict[str, Any]:
        return _read_observation_dict(self.session_dir, RobotClient(self.session_dir, body))

    def locate_pixels(
        self, body: str, image: str, pixels: Sequence[Sequence[float]]
    ) -> dict[str, Any]:
        robot = RobotClient(self.session_dir, body)
        located = robot.locate_pixels(resolve_path(self.session_dir, image), pixels)
        arms = self._arms_state(body)
        to_grippers = {arm: np.linalg.inv(pose_matrix(state["ee_pose"])) for arm, state in arms.items()}
        for entry in located["points"]:
            point = entry["point"]
            entry["from_gripper"] = None if point is None else {
                arm: dict(zip(("forward", "left", "up"), (100 * (to_gripper @ [*point, 1.0])[:3]).tolist()))
                for arm, to_gripper in to_grippers.items()
            }
        return rounded(located)

    def read_camera_geometry(self, body: str, image: str) -> dict[str, Any]:
        entry = RobotClient(self.session_dir, body).read_camera(resolve_path(self.session_dir, image))
        return rounded({key: entry[key] for key in ("camera", "intrinsics", "extrinsics")})

    def read_action(self, body: str, arm: str) -> dict[str, Any] | None:
        self._validate_arm(body, arm)
        return self._last_actions.get((body, arm)) or RobotClient(self.session_dir, body).read_action(arm)

    def hold(self, body: str, arm: str) -> None:
        self._validate_arm(body, arm)
        self._held.add((body, arm))

    def release(self, body: str, arm: str) -> None:
        self._validate_arm(body, arm)
        self._held.discard((body, arm))

    def pick_image(self, path: str) -> str:
        resolved = resolve_path(self.session_dir, path)
        if not resolved.is_file():
            raise ValueError(f"picked image {path!r} does not exist")
        shown = relative_path(self.session_dir, resolved)
        if shown not in self.picked_images:
            self.picked_images.append(shown)
        return shown

    def log(self, message: str) -> None:
        self.logs.append(str(message))

    async def send_action(self, body: str, actions: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
        if not actions:
            raise ValueError("send_action requires at least one arm action")
        if len(self.planned_actions) + len(actions) > self.max_steps:
            raise RuntimeError(
                f"dry run exceeded maximum of {self.max_steps} planned actions; check loop bounds"
            )
        record = self.read_body(body)
        arms_state = self._arms_state(body)
        ended: dict[str, dict[str, str]] = {}
        for arm, raw_action in actions.items():
            if arm not in record["arms"]:
                raise RobotError(f"{arm!r} is not an arm of body {body!r}; its arms are {list(record['arms'])}")
            if not isinstance(raw_action, Mapping) or "action_type" not in raw_action:
                raise ValueError(f"action for {arm!r} must be a mapping containing 'action_type'")
            action_type = str(raw_action["action_type"])
            if action_type not in record["actions"]:
                raise RobotError(
                    f"body {body!r} may not send {action_type!r}; its action types are {list(record['actions'])}"
                )
            parameters = dict(raw_action.get("parameters") or {})
            planned = _simulate_action(
                step=len(self.planned_actions) + 1,
                body=body,
                arm=arm,
                action_type=action_type,
                parameters=parameters,
                arm_state=arms_state[arm],
                body_record=record,
                depth_points=self._body_depth_points(body),
            )
            self.planned_actions.append(planned)
            self.warnings.extend(f"step {planned.step} ({arm} {action_type}): {w}" for w in planned.warnings)
            result_text = f"Dry run planned {action_type} on {arm}"
            if planned.move_distance_cm is not None:
                result_text += f" ({planned.move_distance_cm:.1f} cm)"
            ended[arm] = {"status": "completed", "result": result_text}
            self._last_actions[(body, arm)] = {
                "id": f"dry-{planned.step}",
                "action_type": action_type,
                "parameters": rounded(parameters),
                "status": "completed",
                "result": result_text,
            }
        observation = self.read_observation(body)
        return {
            "actions": ended,
            "arms": rounded(json.loads(json.dumps(arms_state))),
            **observation,
            "dry_run": True,
        }

    def _validate_arm(self, body: str, arm: str) -> None:
        record = self.read_body(body)
        if arm not in record["arms"]:
            raise RobotError(f"{arm!r} is not an arm of body {body!r}; its arms are {list(record['arms'])}")

    def _arms_state(self, body: str) -> dict[str, dict[str, Any]]:
        if body not in self._states:
            state = RobotClient(self.session_dir, body).read_state()
            if state is None:
                raise RobotError(f"body {body!r} has no snapshot yet")
            self._states[body] = json.loads(json.dumps(state["arms"]))
        return self._states[body]

    def _body_depth_points(self, body: str) -> np.ndarray | None:
        if body not in self._depth_cache:
            self._depth_cache[body] = _load_body_depth_cloud(self.session_dir, body)
        sample = self._depth_cache[body]
        return None if sample is None else sample.points


class LiveProgramRobot:
    """Robot interface for executing a program inside a `robot_agent` node process.

    Acts on the real robot under the calling node's `(run_id, node_id)` identity, awaits actions until
    completion while checking `node.wait_for_run_permission()` so pause and stop take effect immediately,
    and records every executed step and picked image.
    """

    def __init__(self, node: NodeContext) -> None:
        self.node = node
        self.session_dir = node.session_dir.resolve()
        self.steps: list[ExecutedStep] = []
        self.picked_images: list[str] = []
        self.logs: list[str] = []
        self.touched_bodies: list[str] = []

    def list_bodies(self) -> list[str]:
        return body_names(self.session_dir)

    def read_body(self, body: str) -> dict[str, Any]:
        return RobotClient(self.session_dir, body).read_body()

    def read_state(self, body: str) -> dict[str, Any]:
        state = RobotClient(self.session_dir, body).read_state()
        if state is None:
            raise RobotError(f"body {body!r} has no snapshot yet")
        del state["tick"]
        return rounded(state)

    def read_observation(self, body: str) -> dict[str, Any]:
        return _read_observation_dict(self.session_dir, RobotClient(self.session_dir, body))

    def locate_pixels(
        self, body: str, image: str, pixels: Sequence[Sequence[float]]
    ) -> dict[str, Any]:
        robot = RobotClient(self.session_dir, body)
        located = robot.locate_pixels(resolve_path(self.session_dir, image), pixels)
        state = robot.read_state()
        if state is None:
            raise RobotError(f"body {body!r} has no snapshot yet")
        to_grippers = {arm: np.linalg.inv(pose_matrix(info["ee_pose"])) for arm, info in state["arms"].items()}
        for entry in located["points"]:
            point = entry["point"]
            entry["from_gripper"] = None if point is None else {
                arm: dict(zip(("forward", "left", "up"), (100 * (to_gripper @ [*point, 1.0])[:3]).tolist()))
                for arm, to_gripper in to_grippers.items()
            }
        return rounded(located)

    def read_camera_geometry(self, body: str, image: str) -> dict[str, Any]:
        entry = RobotClient(self.session_dir, body).read_camera(resolve_path(self.session_dir, image))
        return rounded({key: entry[key] for key in ("camera", "intrinsics", "extrinsics")})

    def read_action(self, body: str, arm: str) -> dict[str, Any] | None:
        return rounded(RobotClient(self.session_dir, body).read_action(arm))

    def hold(self, body: str, arm: str) -> None:
        self._acting_client(body).hold(arm)

    def release(self, body: str, arm: str) -> None:
        self._acting_client(body).release(arm)

    def pick_image(self, path: str) -> str:
        resolved = resolve_path(self.session_dir, path)
        if not resolved.is_file():
            raise ValueError(f"picked image {path!r} does not exist")
        shown = relative_path(self.session_dir, resolved)
        if shown not in self.picked_images:
            self.picked_images.append(shown)
        return shown

    def log(self, message: str) -> None:
        self.logs.append(str(message))

    async def send_action(self, body: str, actions: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
        if not await self.node.wait_for_run_permission():
            raise StopRequested("stop requested while running robot program")
        if body not in self.touched_bodies:
            self.touched_bodies.append(body)
        robot = self._acting_client(body)
        sent = robot.send_action(actions)
        idle = [
            f"{arm} of body {name!r}"
            for name in body_names(self.session_dir)
            for arm in self._acting_client(name).held_without_action()
        ]
        if idle:
            raise RobotError(
                f"sent, not started: this node holds {', '.join(idle)} with no action; "
                "release idle arms or send actions to all held arms together"
            )
        while any(robot.read_action(arm)["status"] in UNFINISHED for arm in sent):
            if not await self.node.wait_for_run_permission():
                raise StopRequested("stop requested while waiting for robot action in program")
            await asyncio.sleep(ACTION_POLL)
        ended = {arm: {key: robot.read_action(arm)[key] for key in ("status", "result")} for arm in sent}
        state = robot.read_state()
        if state is None:
            raise RobotError(f"body {body!r} has no snapshot after action")
        tick = state.pop("tick")
        observation = _read_observation_dict(self.session_dir, robot, tick)
        for arm, action in actions.items():
            arm_after = state["arms"].get(arm)
            self.steps.append(
                ExecutedStep(
                    step=len(self.steps) + 1,
                    body=body,
                    arm=arm,
                    action_type=str(action["action_type"]),
                    parameters=rounded(dict(action.get("parameters") or {})),
                    status=str(ended[arm]["status"]),
                    result=str(ended[arm]["result"]),
                    ee_pose_after=None if arm_after is None else rounded(arm_after["ee_pose"]),
                    gripper_after=None if arm_after is None else rounded(arm_after["gripper"]),
                )
            )
        return {"actions": ended, **rounded(state), **observation}

    def _acting_client(self, body: str) -> RobotClient:
        return RobotClient(self.session_dir, body, run=self.node.run_id, node=self.node.node_id)


# -- running programs ----------------------------------------------------------------------


async def dry_run_program(
    session_dir: Path,
    name: str,
    version: int | None,
    *,
    body: str,
    arm: str,
    params: Mapping[str, Any] | None = None,
    timeout: float = DRY_RUN_TIMEOUT,
) -> DryRunReport:
    """Dry-run saved program `name` (latest version when `version` is None) on the current snapshot."""
    meta, source, path = read_program_record(session_dir, name, version)
    check = check_program(source)
    if not check.ok:
        raise ValueError(f"program {name} v{meta.version} failed static checks: {'; '.join(check.errors)}")
    robot = DryRunRobot(session_dir)
    # Verify body & arm exist and capture initial end-effector pose before the program runs.
    initial_state = robot.read_state(body)
    if arm not in initial_state["arms"]:
        raise RobotError(f"{arm!r} is not an arm of body {body!r}; its arms are {list(initial_state['arms'])}")
    initial_pose = rounded(initial_state["arms"][arm]["ee_pose"])
    call_params = dict(params or {})
    # Pass body/arm automatically when the program declares them and the caller omitted them.
    declared = {param.name for param in meta.params}
    if "body" in declared and "body" not in call_params:
        call_params["body"] = body
    if "arm" in declared and "arm" not in call_params:
        call_params["arm"] = arm

    stdout_buf = io.StringIO()
    try:
        run_fn = _load_run_function(name, meta.version, path, source)
        _bind_params(run_fn, call_params)
        with contextlib.redirect_stdout(stdout_buf):
            raw = await asyncio.wait_for(run_fn(robot, **call_params), timeout=timeout)
        outcome = _normalize_outcome(raw)
    except TimeoutError:
        outcome = ProgramResult(ok=False, reason=f"dry run timed out after {timeout:g} s")
    except Exception as e:  # dry-run errors are reported back to the coding agent to fix
        outcome = ProgramResult(ok=False, reason=f"{type(e).__name__}: {e}")

    final_state = robot.read_state(body)["arms"][arm]
    stdout_lines = [*robot.logs, *[line for line in stdout_buf.getvalue().splitlines() if line.strip()]]
    warnings = [*check.warnings, *robot.warnings]
    report = DryRunReport(
        program=name,
        version=meta.version,
        ok=outcome.ok,
        reason=outcome.reason or ("dry run completed" if outcome.ok else "dry run returned ok=False"),
        body=body,
        arm=arm,
        params=rounded(call_params),
        metrics=rounded(outcome.metrics),
        planned_actions=robot.planned_actions,
        warnings=warnings,
        stdout=stdout_lines,
        initial_ee_pose=initial_pose,
        final_ee_pose=rounded(final_state["ee_pose"]),
        final_gripper=rounded(final_state["gripper"]),
    )
    return report


async def execute_program(
    node: NodeContext,
    name: str,
    version: int | None = None,
    *,
    params: Mapping[str, Any] | None = None,
) -> ExecutionReport:
    """Execute saved program `name` inside a `robot_agent` node process against the real robot.

    Propagates `StopRequested` immediately so stopping the node cancels the program cleanly.
    """
    session_dir = node.session_dir
    meta, source, path = read_program_record(session_dir, name, version)
    check = check_program(source)
    if not check.ok:
        raise NodeError(f"program {name} v{meta.version} failed static checks: {'; '.join(check.errors)}")
    robot = LiveProgramRobot(node)
    call_params = dict(params or {})
    stdout_buf = io.StringIO()
    try:
        run_fn = _load_run_function(name, meta.version, path, source)
        _bind_params(run_fn, call_params)
        with contextlib.redirect_stdout(stdout_buf):
            raw = await run_fn(robot, **call_params)
        outcome = _normalize_outcome(raw)
    except StopRequested:
        raise
    except Exception as e:  # runtime errors inside a program are returned cleanly to robot_agent
        outcome = ProgramResult(ok=False, reason=f"{type(e).__name__}: {e}")

    # Collect final arm states and selected images (falling back to final observation images).
    primary_body = (
        str(call_params["body"])
        if isinstance(call_params.get("body"), str) and call_params["body"] in body_names(session_dir)
        else (robot.touched_bodies[-1] if robot.touched_bodies else None)
    )
    final_arms: dict[str, dict[str, Any]] = {}
    images = list(robot.picked_images)
    for item in outcome.images:
        shown = relative_path(session_dir, resolve_path(session_dir, item))
        if shown not in images:
            images.append(shown)
    if primary_body is not None:
        final_state = robot.read_state(primary_body)
        final_arms = {
            arm: {"ee_pose": info["ee_pose"], "gripper": info["gripper"]}
            for arm, info in final_state["arms"].items()
        }
        if not images:
            obs = robot.read_observation(primary_body)
            images = [camera["image"] for camera in obs["cameras"].values()]

    stdout_lines = [*robot.logs, *[line for line in stdout_buf.getvalue().splitlines() if line.strip()]]
    return ExecutionReport(
        program=name,
        version=meta.version,
        ok=outcome.ok,
        reason=outcome.reason or ("program completed" if outcome.ok else "program reported failure"),
        params=rounded(call_params),
        metrics=rounded(outcome.metrics),
        steps=robot.steps,
        stdout=stdout_lines,
        arms=final_arms,
        images=images,
    )


# -- internal helpers ----------------------------------------------------------------------


def _validate_program_name(name: str) -> None:
    if not PROGRAM_NAME.match(name):
        raise ValueError(
            f"program name {name!r} must start with a lowercase letter and hold only lowercase letters, digits and '_'"
        )


def _write_meta(session_dir: Path, meta: ProgramMeta) -> None:
    path = program_meta_path(session_dir, meta.name, meta.version)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(meta.model_dump_json(indent=2) + "\n", encoding="utf-8")


def _read_observation_dict(
    session_dir: Path, robot: RobotClient, tick: int | None = None
) -> dict[str, Any]:
    observation = robot.read_observation(tick)
    if observation is None:
        raise RobotError(f"body {robot.body!r} has no observation yet")
    cameras = {
        name: {
            "image": relative_path(session_dir, camera["image"]),
            "depth": relative_path(session_dir, camera["depth"]) if camera["depth"] is not None else None,
        }
        for name, camera in observation["cameras"].items()
    }
    return {"cameras": cameras, "extra": observation["extra"]}


def _load_run_function(name: str, version: int, path: Path, source: str) -> Any:
    """Compile and load a program file into a fresh module pre-populated with safe math and frame helpers."""
    module_name = f"{_PROGRAM_PACKAGE}.{name}_v{version}"
    module = ModuleType(module_name)
    module.__file__ = str(path)
    module.__dict__.update({
        "np": np,
        "math": math,
        "pose_matrix": pose_matrix,
        "matrix_pose": matrix_pose,
        "pose_to_body": pose_to_body,
        "pose_to_world": pose_to_world,
        "ProgramResult": ProgramResult,
    })
    exec(compile(source, str(path), "exec", dont_inherit=True), module.__dict__)
    run_fn = module.__dict__.get("run")
    if not inspect.iscoroutinefunction(run_fn):
        raise TypeError(f"{path.name}: `run` must be an async function")
    return run_fn


def _bind_params(run_fn: Any, params: Mapping[str, Any]) -> None:
    """Validate parameter names and required arguments against `run`'s signature before invocation."""
    sig = inspect.signature(run_fn)
    try:
        sig.bind(object(), **params)
    except TypeError as e:
        raise ValueError(f"invalid parameters for run{sig}: {e}") from None


def _normalize_outcome(raw: Any) -> ProgramResult:
    if isinstance(raw, ProgramResult):
        return raw
    if isinstance(raw, Mapping):
        return ProgramResult(
            ok=bool(raw.get("ok", True)),
            reason=str(raw.get("reason", "")),
            metrics=dict(raw.get("metrics") or {}),
            images=[str(item) for item in raw.get("images") or ()],
        )
    if raw is None:
        return ProgramResult(ok=True, reason="completed")
    raise TypeError(
        f"program `run` returned {type(raw).__name__}; return ProgramResult or a dict with ok/reason/metrics/images"
    )


def _simulate_action(
    *,
    step: int,
    body: str,
    arm: str,
    action_type: str,
    parameters: dict[str, Any],
    arm_state: dict[str, Any],
    body_record: dict[str, Any],
    depth_points: np.ndarray | None,
) -> PlannedAction:
    """Validate one action and advance the dry-run arm state copy."""
    start_pose = [float(x) for x in arm_state["ee_pose"]]
    gripper_before = float(arm_state["gripper"])
    target_pose = list(start_pose)
    gripper_after = gripper_before
    warnings: list[str] = []
    contact_points: int | None = None

    if action_type == "move_ee":
        pose = _check_pose(parameters.get("pose"))
        target_pose = pose
        if "gripper" in parameters and parameters["gripper"] is not None:
            gripper_after, contact_points, grip_warn = _simulate_gripper(
                _check_unit(parameters["gripper"], "gripper"),
                target_pose,
                body_record["grippers"].get(arm) or [],
                depth_points,
            )
            warnings.extend(grip_warn)
    elif action_type in EGO_ACTIONS:
        key, axis, sign, is_rotation = EGO_ACTIONS[action_type]
        amount = _check_positive(parameters.get(key), key)
        frame = pose_matrix(start_pose)
        if is_rotation:
            angle = math.radians(amount) * sign
            frame[:3, :3] = frame[:3, :3] @ _axis_rotation(axis, angle)
        else:
            delta = np.zeros(3)
            delta[axis] = (amount / 100.0) * sign
            frame[:3, 3] = frame[:3, 3] + frame[:3, :3] @ delta
        target_pose = matrix_pose(frame)
    elif action_type == "set_gripper":
        requested = _check_unit(parameters.get("gripper"), "gripper")
        gripper_after, contact_points, grip_warn = _simulate_gripper(
            requested,
            start_pose,
            body_record["grippers"].get(arm) or [],
            depth_points,
        )
        warnings.extend(grip_warn)
    elif action_type == "move_joints":
        joints = parameters.get("joints")
        if not isinstance(joints, Sequence) or isinstance(joints, (str, bytes)) or len(joints) != 6:
            raise ValueError("move_joints requires 'joints' as a sequence of 6 numbers")
        parsed = [_check_finite(value, "joints") for value in joints]
        arm_state["joint_positions"] = parsed
        if "gripper" in parameters and parameters["gripper"] is not None:
            gripper_after = _check_unit(parameters["gripper"], "gripper")
    elif action_type == "go_home":
        open_gripper = parameters.get("open_gripper", True)
        if not isinstance(open_gripper, bool):
            raise ValueError(f"go_home 'open_gripper' must be a boolean, got {open_gripper!r}")
        arm_state["joint_positions"] = [0.0] * 6
        if open_gripper:
            gripper_after = 1.0
    elif action_type == "stay":
        steps = parameters.get("steps", 1)
        if isinstance(steps, bool) or not isinstance(steps, int) or steps < 1:
            raise ValueError(f"stay 'steps' must be an integer >= 1, got {steps!r}")

    distance_cm, rotation_deg = _pose_delta(start_pose, target_pose)
    if target_pose[2] < -0.05:
        warnings.append(f"target z={target_pose[2]:.{DECIMALS}f} m is below table level")
    if distance_cm > 80.0:
        warnings.append(f"large single move of {distance_cm:.1f} cm; check target coordinates")

    arm_state["ee_pose"] = target_pose
    arm_state["gripper"] = gripper_after
    return PlannedAction(
        step=step,
        body=body,
        arm=arm,
        action_type=action_type,
        parameters=rounded(parameters),
        start_ee_pose=rounded(start_pose),
        target_ee_pose=rounded(target_pose),
        gripper_before=rounded(gripper_before),
        gripper_after=rounded(gripper_after),
        move_distance_cm=round(distance_cm, 2),
        rotation_deg=round(rotation_deg, 2),
        contact_points=contact_points,
        warnings=warnings,
    )


def _simulate_gripper(
    requested: float,
    ee_pose: list[float],
    gripper_parts: list[dict[str, Any]],
    depth_points: np.ndarray | None,
) -> tuple[float, int | None, list[str]]:
    """Estimate gripper opening after a command, using measured depth points when closing."""
    if requested >= 0.25 or depth_points is None or len(depth_points) == 0:
        return requested, None, []
    frame = pose_matrix(ee_pose)
    # Transform depth points from body frame into the end-effector's local frame.
    local = (depth_points - frame[:3, 3]) @ frame[:3, :3]
    if gripper_parts:
        gripper = Gripper(gripper_parts, 1.0)
        inside = ((local >= gripper.between[0]) & (local <= gripper.between[1])).all(axis=1)
    else:
        inside = np.linalg.norm(local, axis=1) <= _GRASP_RADIUS
    hits = local[inside]
    count = int(len(hits))
    if count < _CONTACT_POINTS:
        return (
            _CLOSED_ON_NOTHING,
            count,
            [f"closing at {rounded(ee_pose[:3])} finds only {count} depth point(s) between fingers"],
        )
    # Estimate grasped object width along the finger-closing axis (local y), mapped to RoboDojo's reading scale.
    span_m = float(np.percentile(hits[:, 1], 90) - np.percentile(hits[:, 1], 10))
    estimated = float(np.clip((span_m * 100.0 + 2.0) / 10.8, 0.28, 0.85))
    return max(requested, estimated), count, []


def _load_body_depth_cloud(session_dir: Path, body: str) -> _DepthSample | None:
    """Back-project the latest snapshot's measured depth pixels into the body's frame, thinned to 5 mm voxels."""
    robot = RobotClient(session_dir, body)
    observation = robot.read_observation()
    if observation is None:
        return None
    clouds: list[np.ndarray] = []
    for camera in observation["cameras"].values():
        if camera["depth"] is None:
            continue
        with np.load(camera["depth"]) as archive:
            depth = archive["depth"]
        valid = np.isfinite(depth) & (depth > 0.02)
        if not valid.any():
            continue
        rows, cols = np.nonzero(valid)
        d = depth[rows, cols].astype(np.float64)
        intrinsics = np.asarray(camera["intrinsics"], dtype=np.float64)
        extrinsics = np.asarray(camera["extrinsics"], dtype=np.float64)
        x = (cols - intrinsics[0, 2]) * d / intrinsics[0, 0]
        y = (rows - intrinsics[1, 2]) * d / intrinsics[1, 1]
        cam_pts = np.stack((x, y, d), axis=-1)
        body_pts = cam_pts @ extrinsics[:3, :3].T + extrinsics[:3, 3]
        clouds.append(body_pts)
    if not clouds:
        return None
    merged = np.concatenate(clouds, axis=0)
    _, first = np.unique(np.floor(merged / 0.005).astype(np.int64), axis=0, return_index=True)
    return _DepthSample(points=merged[first])


def _check_pose(value: Any) -> list[float]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)) or len(value) != 7:
        raise ValueError(f"move_ee 'pose' must be [x, y, z, qw, qx, qy, qz], got {value!r}")
    coords = [_check_finite(item, "pose") for item in value]
    q = np.asarray(coords[3:], dtype=float)
    norm = float(np.linalg.norm(q))
    if norm < 1e-6:
        raise ValueError("move_ee 'pose' quaternion must be non-zero")
    q = q / norm
    return [*coords[:3], *q.tolist()]


def _check_unit(value: Any, name: str) -> float:
    number = _check_finite(value, name)
    if not (0.0 <= number <= 1.0):
        raise ValueError(f"{name!r} must lie in [0, 1], got {number}")
    return number


def _check_positive(value: Any, name: str) -> float:
    number = _check_finite(value, name)
    if number <= 0.0:
        raise ValueError(f"{name!r} must be above 0, got {number}")
    return number


def _check_finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ValueError(f"{name!r} must be a finite number, got {value!r}")
    return float(value)


def _axis_rotation(axis: int, angle: float) -> np.ndarray:
    c, s = math.cos(angle), math.sin(angle)
    if axis == 0:
        return np.array([[1.0, 0.0, 0.0], [0.0, c, -s], [0.0, s, c]])
    if axis == 1:
        return np.array([[c, 0.0, s], [0.0, 1.0, 0.0], [-s, 0.0, c]])
    return np.array([[c, -s, 0.0], [s, c, 0.0], [0.0, 0.0, 1.0]])


def _pose_delta(start: Sequence[float], end: Sequence[float]) -> tuple[float, float]:
    """Translation distance in cm and rotation angle in degrees between two poses."""
    a, b = pose_matrix(start), pose_matrix(end)
    distance_cm = float(np.linalg.norm(b[:3, 3] - a[:3, 3]) * 100.0)
    cos_angle = float(np.clip((np.trace(a[:3, :3].T @ b[:3, :3]) - 1.0) / 2.0, -1.0, 1.0))
    return distance_cm, math.degrees(math.acos(cos_angle))
