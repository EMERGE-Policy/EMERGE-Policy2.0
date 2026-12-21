"""action.json: for every arm of one body, who holds it and its current action.

    {
      "left_arm": {
        "holder": {"run": "...", "node": "..."} | null,
        "action": {"id", "run", "action_type", "parameters", "status", ...} | null
      },
      ...
    }

Nodes take and release arms and send actions; the simulation starts and ends the actions. Both change the
file only through `ActionFile.edit`, under its lock.

An action goes

    pending  ->  running  ->  completed | failed

A node sends it; the simulation starts it, and ends it with a result: one readable sentence, the driver's.
Whether it failed follows from the sentence (`status_of`).

An arm keeps its **current** action only: the one it is doing, or the one it did last. A new action takes
its place, so the file stays the same size however long a conversation runs, and each tick reads it in the
same time. The simulation writes every action that ends, once, to the body's history.jsonl: the record keeps
the requesting node and, for an action that completed an execution, the snapshot pair around it. A node reads
the completed records through `RobotClient.read_history`, not on the simulation's tick. Only the simulation
writes the file, and only adds lines, so it takes no lock.

The **holder** of an arm is the node of a run that has it to itself: while it holds the arm and the arm has
no action, the simulation waits for it. A holder of another run than the one being served counts as nobody.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from typing import Any

from robot.base.errors import RobotError
from robot.base.protocol.fileio import edit_json, read_json
from robot.base.protocol.paths import action_path


class Status(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


UNFINISHED = frozenset({Status.PENDING, Status.RUNNING})

# How a result sentence says it failed, as in 1.0.
_FAILURE_OPENINGS = ("error:", "failed:", "unknown action")


def status_of(result: str) -> Status:
    """FAILED for a result sentence that reports a failure, COMPLETED for any other."""
    sentence = result.strip().lower()
    if sentence.startswith(_FAILURE_OPENINGS) or " failed" in sentence:
        return Status.FAILED
    return Status.COMPLETED


def new_id() -> str:
    """A short opaque id for one action."""
    return uuid.uuid4().hex[:12]


def now() -> str:
    """UTC wall-clock time, e.g. 2026-11-02T10:00:01.123Z."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class Holder:
    """The node of a run that holds an arm."""

    run: str
    node: str

    @classmethod
    def from_json(cls, value: Any) -> Holder | None:
        if value is None:
            return None
        if not isinstance(value, dict) or not isinstance(value.get("run"), str) or not isinstance(value.get("node"), str):
            raise RobotError(f"not a holder: {value!r}")
        return cls(value["run"], value["node"])

    def to_json(self) -> dict[str, str]:
        return {"run": self.run, "node": self.node}


@dataclass
class Action:
    """One action asked of one arm, and how it went.

    The node that sends it gives `run`, `action_type` and `parameters`: what the arm is to do, never for how
    many ticks, which is the driver's to work out. The simulation fills in the rest as the action starts and
    ends. Its JSON form is every field that is set, in this order; a key it does not know is ignored on reading.
    """

    id: str
    run: str
    action_type: str
    parameters: dict[str, Any] = field(default_factory=dict)
    status: Status = Status.PENDING
    started_at: str | None = None
    result: str | None = None
    finished_at: str | None = None
    duration_ms: int | None = None
    # The node within `run` that sent it, and the snapshots on either side of the execution that carried it out.
    # History records written before these fields existed leave them out.
    node: str | None = None
    before_tick: int | None = None
    after_tick: int | None = None

    def __post_init__(self) -> None:
        # A status read from a file becomes a Status.
        if self.status is not None:
            try:
                self.status = Status(self.status)
            except ValueError:
                raise RobotError(f"action {self.id}: unknown status {self.status!r}") from None

    @property
    def unfinished(self) -> bool:
        """Whether it is still pending or running."""
        return self.status in UNFINISHED

    def start(self) -> None:
        self.status = Status.RUNNING
        self.started_at = now()

    def end(self, result: str, duration_ms: int | None = None) -> None:
        """End it with `result`; the status follows from the sentence."""
        self.status = status_of(result)
        self.result = result
        self.finished_at = now()
        self.duration_ms = duration_ms

    @classmethod
    def from_json(cls, value: Any) -> Action:
        if not isinstance(value, dict):
            raise RobotError(f"an action must be a JSON object, got {value!r}")
        known = {item.name for item in fields(cls)}
        try:
            return cls(**{key: item for key, item in value.items() if key in known})
        except TypeError as e:
            raise RobotError(f"not a valid action: {value!r} ({e})") from None

    def to_json(self) -> dict[str, Any]:
        return {key: item for key, item in asdict(self).items() if item is not None}


@dataclass
class Arm:
    """One arm: who holds it, and its current action: the one it is doing, or the one it did last."""

    holder: Holder | None = None
    action: Action | None = None

    @classmethod
    def from_json(cls, value: Any) -> Arm:
        if not isinstance(value, dict):
            raise RobotError(f"not an arm: {value!r}")
        action = value.get("action")
        return cls(
            holder=Holder.from_json(value.get("holder")),
            action=None if action is None else Action.from_json(action),
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "holder": self.holder.to_json() if self.holder else None,
            "action": self.action.to_json() if self.action else None,
        }


@dataclass
class ActionFile:
    """The whole of action.json: every arm, by name, in the order the simulation lists them."""

    arms: dict[str, Arm] = field(default_factory=dict)

    def arm(self, name: str) -> Arm:
        """The arm called `name`. Raises when the simulation has listed no arm yet, or not this one."""
        if not self.arms:
            raise RobotError("action.json lists no arms yet; is the simulation running?")
        if name not in self.arms:
            raise RobotError(f"no arm {name!r}; the arms are {list(self.arms)}")
        return self.arms[name]

    def unfinished(self, status: Status | None = None) -> dict[str, Action]:
        """Every arm's current action that has not ended, by arm; given `status`, only those in it."""
        found: dict[str, Action] = {}
        for name, arm in self.arms.items():
            action = arm.action
            if action is None or not action.unfinished:
                continue
            if status is None or action.status == status:
                found[name] = action
        return found

    @classmethod
    def from_json(cls, value: Any) -> ActionFile:
        if not isinstance(value, dict):
            raise RobotError(f"action.json must hold a JSON object, got {type(value).__name__}")
        return cls({name: Arm.from_json(arm) for name, arm in value.items()})

    def to_json(self) -> dict[str, Any]:
        return {name: arm.to_json() for name, arm in self.arms.items()}

    @classmethod
    def read(cls, folder: Path) -> ActionFile:
        """action.json as it is now; no file reads as no arms."""
        return cls.from_json(read_json(action_path(folder)) or {})

    @classmethod
    @contextmanager
    def edit(cls, folder: Path) -> Iterator[ActionFile]:
        """Change action.json under its lock. Nothing is written when the body raises."""
        with edit_json(action_path(folder)) as value:
            action_file = cls.from_json(value)
            yield action_file
            value.clear()
            value.update(action_file.to_json())
