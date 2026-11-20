"""The main agent's tools, one module per subject, every tool a plain function defined at import.

    catalog     the node types there are, and the workspace's skills
    robot       the conversation's robot: its bodies, what they show, acting on them
    files       reading and editing the conversation's files
    graph       committing the graph file, looking at the graph, generated node code
    execution   the current run: starting it, looking at it, pausing, stopping, messaging nodes
    memory      the conversation's memory

Each module lists its tools in `TOOLS`, and agent.py gives the main agent all of them, in that order;
the one tool that depends on the workspace, `use_skill`, is made when the agent starts. A tool's first
parameter is the turn's run context, `ctx: RunContext[ToolContext]`, handed to it at every call: it
reaches what it works on through `ctx.deps`, and the model never sees it (agent/tool.py).

A tool's docstring is all the model is told about it: what it does, when to use it, what it returns
and the rules of using it, with an `Args:` entry for every parameter. A rule about using one tool goes
into that tool's docstring, not into a prompt file. A tool that acts on the real world says so with
`needs_approval` (agent/permissions.py). Tools are registered in code, never configured in JSON.

A tool reports a failure the model can act on by raising `ToolError` (or any exception):
`Tool.invoke` turns it into an error result instead of breaking the turn.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from emerge.exceptions import ToolError
from emerge.runtime.run import ENDED_STATUSES

if TYPE_CHECKING:
    from emerge.agent.memory import MemoryStore
    from emerge.agent.session import Session
    from emerge.agent.skills import SkillStore
    from emerge.config import WorkspaceConfig
    from emerge.graph.registry import NodeRegistry
    from emerge.runtime.service import RuntimeService
    from emerge.storage.base import Storage


@dataclass(frozen=True, slots=True)
class ToolContext:
    """What the tools of one conversation act on: the `deps` of the main agent's run contexts."""

    # The conversation's folder: the root of every path the tools take and hand out.
    session_dir: Path
    config: WorkspaceConfig
    storage: Storage
    runtime: RuntimeService
    registry: NodeRegistry
    session: Session
    memory: MemoryStore
    skills: SkillStore
    # Per run, the commit refused last, as (graph version, digest of the file, replace): the same file is not
    # sent again unchanged.
    refused_commits: dict[str, tuple[int, str, tuple[str, ...]]] = field(default_factory=dict)

    def run_id(self) -> str:
        """The session's current run, which graph and execution tools act on."""
        run_id = self.session.current_run_id
        if run_id is None:
            raise ToolError("there is no run yet; start_run creates one")
        return run_id

    def relative(self, path: str | Path) -> str:
        """`path` as the model should write it: relative to the conversation's folder."""
        try:
            return Path(path).resolve().relative_to(self.session_dir.resolve()).as_posix()
        except ValueError:
            return str(path)

    def held_run_id(self) -> str:
        """The current run, which the runtime still holds, ended or not; for looking at it."""
        run_id = self.run_id()
        if any(run.run_id == run_id for run in self.runtime.runs()):
            return run_id
        raise ToolError(f"run {run_id} has ended and is no longer held; start_run begins a new one")

    def open_run_id(self) -> str:
        """The current run, which must not have ended; for changing it."""
        run_id = self.held_run_id()
        status = next(run.status for run in self.runtime.runs() if run.run_id == run_id)
        if status in ENDED_STATUSES:
            raise ToolError(f"run {run_id} has ended ({status}); start_run begins a new one")
        return run_id
