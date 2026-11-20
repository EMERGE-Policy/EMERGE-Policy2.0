"""Per-turn runtime state and budgets. Never sent to the model."""

import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Generic, TypeVar

from emerge.models.types import Usage

# What the tools of one agent act on, reached through `RunContext.deps`: the main agent's is
# `agent.tools.ToolContext`; an agent node brings its own.
DepsT = TypeVar("DepsT")


@dataclass(frozen=True, slots=True)
class RunLimits:
    """Budget for one turn. None means unlimited."""

    max_iterations: int | None = None
    max_input_tokens: int | None = None
    max_output_tokens_total: int | None = None
    max_tool_calls: int | None = None

    @classmethod
    def from_config(cls, limits: Any) -> "RunLimits":
        """Copy `config.AgentConfig.limits`; taken duck-typed so agent/ does not import config.py."""
        data = limits.model_dump() if hasattr(limits, "model_dump") else dict(limits)
        return cls(**{name: data.get(name) for name in cls.__dataclass_fields__})


@dataclass(slots=True)
class RunContext(Generic[DepsT]):
    """Created once per `run_turn()`, passed to every middleware and tool call of that turn.

    A tool whose first parameter is a `RunContext` is handed this one when it is called (agent/tool.py) and
    reaches what it works on through `deps`, as with Pydantic AI's `RunContext` or the OpenAI Agents SDK's
    `RunContextWrapper`. The model never sees it: it is not one of the tool's parameters in the schema.
    """

    run_id: str
    workspace: Path
    deps: DepsT = None  # type: ignore[assignment]
    intent_counter: int = 0
    usage: Usage = field(default_factory=Usage)

    @classmethod
    def create(
        cls, workspace: Path, *, deps: Any = None, intent_counter: int = 0, run_id: str | None = None
    ) -> "RunContext":
        return cls(run_id=run_id or uuid.uuid4().hex[:12], workspace=workspace, deps=deps, intent_counter=intent_counter)

    def record_usage(self, usage: Usage) -> None:
        self.usage = self.usage + usage
