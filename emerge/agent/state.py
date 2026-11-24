"""What one turn of an agent carries along: its context and its budget. Never sent to the model.

A turn is one go of the agent loop: from a message that starts it, model call after tool call, until the
model is done or a limit is reached. Not to be confused with a run, which is one execution of a graph.
"""

import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Generic, TypeVar

from emerge.models.types import Usage

# What the tools of one agent act on, reached through `TurnContext.deps`: the main agent's is
# `agent.tools.MainAgentDeps`, the robot agent's `nodes.robot_agent.tools.RobotAgentDeps`. The library's
# tools read only what every agent's has: `tools_library.LibraryDeps`.
DepsT = TypeVar("DepsT")


@dataclass(frozen=True, slots=True)
class TurnLimits:
    """Budget for one turn. None means unlimited."""

    max_iterations: int | None = None
    max_input_tokens: int | None = None
    max_output_tokens_total: int | None = None
    max_tool_calls: int | None = None

    @classmethod
    def from_config(cls, limits: Any) -> "TurnLimits":
        """Copy `config.AgentConfig.limits`; taken duck-typed so agent/ does not import config.py."""
        data = limits.model_dump() if hasattr(limits, "model_dump") else dict(limits)
        return cls(**{name: data.get(name) for name in cls.__dataclass_fields__})


@dataclass(slots=True)
class TurnContext(Generic[DepsT]):
    """Created once per `run_turn()`, passed to every middleware and tool call of that turn.

    A tool whose first parameter is a `TurnContext` is handed this one when it is called (agent/tool.py) and
    reaches what it works on through `deps`, as with Pydantic AI's `RunContext` or the OpenAI Agents SDK's
    `RunContextWrapper`. The model never sees it: it is not one of the tool's parameters in the schema.
    `TurnContext[X]` in a tool's signature says what the tool needs `deps` to be, and so which agents can
    use it. `usage` adds up the tokens of the turn's model calls, which the turn's limits are checked against.
    """

    # The id the loop stamps the turn's events with. The main agent gives its session's id, and its emitter
    # restamps every event with the session's current run.
    run_id: str
    # The folder the turn works in; the loop does not use it. The main agent gives its conversation's folder.
    workspace: Path
    deps: DepsT = None  # type: ignore[assignment]
    # How many of the user's messages and commands the conversation holds, as of the request being built:
    # the main agent moves it on whenever it takes the inbox in before a model call, and its `StaleCallGuard`
    # reads it.
    intent_counter: int = 0
    usage: Usage = field(default_factory=Usage)

    @classmethod
    def create(
        cls, workspace: Path, *, deps: Any = None, intent_counter: int = 0, run_id: str | None = None
    ) -> "TurnContext":
        return cls(run_id=run_id or uuid.uuid4().hex[:12], workspace=workspace, deps=deps, intent_counter=intent_counter)

    def record_usage(self, usage: Usage) -> None:
        self.usage = self.usage + usage
