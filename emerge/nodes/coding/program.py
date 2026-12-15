"""A bounded action program and its first decision on a recorded trial.

An action is compared by what goes to RobotClient. Its postcondition may change between
versions. Only an identical action prefix earns the right to read the corresponding
observations. A preview with no trial has no post-action evidence at all.
"""

from __future__ import annotations

import ast
import hashlib
import math
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, model_validator

from emerge.exceptions import ToolError

Name = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,39}$")]
Pose = tuple[FiniteFloat, FiniteFloat, FiniteFloat, FiniteFloat, FiniteFloat, FiniteFloat, FiniteFloat]
MAX_STEPS = 8
Verdict = Literal["met", "missed", "inconclusive"]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class Expectation(_Record):
    """The operator's independently stated decision at a recorded observation."""

    after: int = Field(ge=1, le=MAX_STEPS)
    expected: Literal["stop", "continue"]


class Request(_Record):
    """Ask for a single contact segment. For a revision, give the previous version and what went wrong."""

    name: Name = Field(description="A short lower-case name, starting with a letter. Keep it when revising.")
    body: str = Field(min_length=1, description="Your own body.")
    arm: str = Field(min_length=1, description="One arm of this body. Hold it before calling the program.")
    goal: str = Field(min_length=1, max_length=1600, description="What to do and check, including any failed attempt.")
    poses: dict[Name, Pose] = Field(
        default_factory=dict, max_length=MAX_STEPS,
        description="Named end-effector targets in this body's frame, [x,y,z,qw,qx,qy,qz] in metres. No world poses.",
    )
    previous: int = Field(default=0, ge=0, description="0 for a new name. Otherwise its last delivered version.")
    check: Expectation | None = Field(default=None, description="Set by request_revision with the recorded trial.")

    @model_validator(mode="after")
    def _unit_quaternions(self) -> Request:
        for name, pose in self.poses.items():
            if not math.isclose(math.hypot(*pose[3:]), 1.0, abs_tol=0.001):
                raise ValueError(f"target {name!r} needs a unit quaternion")
        return self


class Reading(_Record):
    """Numbers from one arm at one tick, copied before the next action can change them."""

    tick: int = Field(ge=0)
    gripper: float
    ee_pose: Pose

    @classmethod
    def from_state(cls, state: dict[str, Any] | None, arm: str) -> Reading:
        if state is None or arm not in state["arms"]:
            raise ToolError(f"no state for arm {arm!r}")
        entry = state["arms"][arm]
        return cls(tick=state["tick"], gripper=entry["gripper"], ee_pose=entry["ee_pose"])


class Step(_Record):
    """The action to send and the measurement its result has to satisfy."""

    kind: Literal["set_gripper", "move_ee", "stay"]
    parameters: dict[str, Any]
    limits: tuple[float, float] | None = None

    @property
    def action(self) -> dict[str, Any]:
        return {"action_type": self.kind, "parameters": self.parameters}

    def rejection(self, after: Reading) -> str | None:
        """An ended action may still have stopped short of its target."""
        if self.limits is None:
            return None
        first, second = self.limits
        if self.kind == "set_gripper":
            if not first <= after.gripper <= second:
                return f"gripper {after.gripper:.5f} outside [{first:g}, {second:g}] at tick {after.tick}"
            return None
        pose = self.parameters["pose"]
        cm = math.dist(after.ee_pose[:3], pose[:3]) * 100
        actual, target = after.ee_pose[3:], pose[3:]
        norm = math.hypot(*actual) * math.hypot(*target)
        if norm == 0:
            return f"invalid measured orientation at tick {after.tick}"
        dot = abs(sum(a * b for a, b in zip(actual, target))) / norm
        degrees = math.degrees(2 * math.acos(min(dot, 1.0)))
        if cm > first or degrees > second:
            return f"pose error {cm:.3f} cm, {degrees:.2f} deg exceeds {first:g} cm, {second:g} deg at tick {after.tick}"
        return None


def _step(statement: ast.stmt, request: Request) -> Step:
    """Compile one literal call. Nothing in the submitted text is evaluated as Python."""
    if not isinstance(statement, ast.Expr) or not isinstance(statement.value, ast.Call):
        raise ToolError(f"line {statement.lineno}: expected grip, move or stay")
    call = statement.value
    if not isinstance(call.func, ast.Name) or call.keywords or not all(isinstance(a, ast.Constant) for a in call.args):
        raise ToolError(f"line {call.lineno}: use positional literals only")
    name = call.func.id
    args = [item.value for item in call.args]
    if name == "stay" and len(args) == 1 and type(args[0]) is int and 1 <= args[0] <= 10:
        return Step(kind="stay", parameters={"steps": args[0]})
    if len(args) == 3 and all(type(n) in (int, float) and 0 <= n <= 180 for n in args[1:]):
        target, a, b = args
        if name == "grip" and type(target) in (int, float) and 0 <= target <= 1 and a <= b <= 1:
            return Step(kind="set_gripper", parameters={"gripper": float(target)}, limits=(a, b))
        if name == "move" and isinstance(target, str) and target in request.poses and 0 < a <= 5 and 0 < b <= 30:
            return Step(kind="move_ee", parameters={"pose": list(request.poses[target])}, limits=(a, b))
    raise ToolError(f"line {call.lineno}: invalid {name!r} arguments or unknown target, check the program signature")


def _expand(source: str) -> list[ast.stmt]:
    """Keep each occurrence separate so a correction can name one iteration of a repeated action."""
    if len(source) > 4096:
        raise ToolError("program exceeds 4096 characters")
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError) as error:
        raise ToolError(f"invalid program: {error}") from None
    calls = []
    for statement in tree.body:
        if isinstance(statement, ast.For):
            loop = statement.iter
            if not (
                isinstance(statement.target, ast.Name) and statement.target.id == "_" and not statement.orelse
                and isinstance(loop, ast.Call) and isinstance(loop.func, ast.Name) and loop.func.id == "range"
                and not loop.keywords and len(loop.args) == 1 and isinstance(loop.args[0], ast.Constant)
                and type(loop.args[0].value) is int and 1 <= loop.args[0].value <= 3
            ):
                raise ToolError("the only loop is for _ in range(n) with literal n from 1 to 3")
            calls.extend(statement.body * loop.args[0].value)
        else:
            calls.append(statement)
    if not 1 <= len(calls) <= MAX_STEPS:
        raise ToolError(f"a program takes 1 to {MAX_STEPS} steps")
    return calls


def compile_steps(source: str, request: Request, actions: set[str]) -> tuple[Step, ...]:
    """Read the complete action subset before the first command can leave the operator."""
    steps = tuple(_step(call, request) for call in _expand(source))
    for step in steps:
        if step.kind not in actions:
            raise ToolError(f"body {request.body!r} does not offer {step.kind!r}")
    return steps


def change_grip_check(source: str, request: Request, after: int, low: float, high: float) -> str:
    """Rebuild one guard, preserving the gripper command and every other action and check."""
    calls = _expand(source)
    if not 1 <= after <= len(calls):
        raise ToolError("choose a step of the previous program")
    step = _step(calls[after - 1], request)
    if step.kind != "set_gripper" or not 0 <= low <= high <= 1:
        raise ToolError("choose a grip step and a measured opening range within 0..1")
    lines = [ast.unparse(call) for call in calls]
    lines[after - 1] = f"grip({step.parameters['gripper']!r}, {low!r}, {high!r})"
    return "\n".join(lines)


class Sample(_Record):
    """The observed outcome of exactly one dispatched action."""

    action: dict[str, Any]
    action_id: str
    status: Literal["completed", "failed"]
    result: str
    after: Reading


class Trial(_Record):
    """Evidence for one delivered program. Its digest binds the request, arm, parameters and initial tick."""

    digest: str
    samples: list[Sample] = Field(min_length=1, max_length=MAX_STEPS)

    def validate_for(self, program: Program, check: Expectation) -> None:
        """A partial recording may end early but cannot skip a step, reuse an action or outlive a stop."""
        if self.digest != program.digest:
            raise ToolError("trial digest does not match the previous version")
        if check.after > len(self.samples):
            raise ToolError("the requested decision is beyond the recorded observations")
        steps = tuple(_step(call, program.request) for call in _expand(program.source))
        prefix = replay(steps, self.samples)
        if prefix.matched != len(self.samples):
            raise ToolError("the trial is not an executed prefix of the previous version")
        seen = set()
        tick = program.before.tick
        for sample in self.samples:
            if not sample.action_id or sample.action_id in seen:
                raise ToolError("the trial needs one distinct id per action")
            seen.add(sample.action_id)
            if sample.after.tick < tick or (sample.status == "completed" and sample.after.tick == tick):
                raise ToolError("the trial has inconsistent observation ticks")
            tick = sample.after.tick


class Decision(_Record):
    """How far a revision can be checked without imagining the rest of the scene."""

    matched: int
    decision: Literal["stop", "changed_action", "unobserved", "finished", "action_failed"]
    reason: str

    def evaluate(self, check: Expectation) -> Verdict:
        """A different earlier command invalidates later evidence. Stopping too early never passes."""
        if self.matched < check.after:
            return "inconclusive" if self.decision in ("changed_action", "unobserved") else "missed"
        if self.matched == check.after and self.decision == "action_failed":
            return "inconclusive"
        if check.expected == "stop":
            return "met" if self.matched == check.after and self.decision == "stop" else "missed"
        if self.matched == check.after and self.decision == "changed_action":
            return "inconclusive"
        continues = self.matched > check.after or self.decision == "unobserved"
        return "met" if continues else "missed"


class Review(_Record):
    """One recorded observation and the revised program's decision on the shared prefix."""

    version: int
    check: Expectation
    decision: Decision
    expectation: Verdict


class Program(_Record):
    """An immutable delivery. The recipient recompiles the source with the same parameters."""

    request: Request
    version: int = Field(ge=1)
    recipient: str
    run: str
    request_seq: int
    before: Reading
    source: str = Field(max_length=4096)
    reviews: tuple[Review, ...] = ()

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()

    @property
    def key(self) -> str:
        """Keep artifact folders short even when the session and run ids are long."""
        return f"v{self.version}-{self.digest[:16]}"


class Case(_Record):
    """A decision specified by the operator on a particular trial of this program name."""

    version: int
    check: Expectation
    trial: Trial

    def review(self, steps: tuple[Step, ...]) -> Review:
        decision = replay(steps, self.trial.samples)
        return Review(version=self.version, check=self.check, decision=decision, expectation=decision.evaluate(self.check))


def replay(steps: tuple[Step, ...], samples: list[Sample]) -> Decision:
    """Never consume the result of a different command, even if the following poses happen to match."""
    for index, step in enumerate(steps):
        if index == len(samples):
            return Decision(matched=index, decision="unobserved", reason=f"step {index + 1} needs a new observation")
        sample = samples[index]
        if sample.action != step.action:
            return Decision(matched=index, decision="changed_action", reason=f"step {index + 1} sends a different action")
        if sample.status != "completed":
            return Decision(matched=index + 1, decision="action_failed", reason=sample.result)
        reason = step.rejection(sample.after)
        if reason:
            return Decision(matched=index + 1, decision="stop", reason=reason)
    return Decision(matched=len(steps), decision="finished", reason="all programmed checks passed")
