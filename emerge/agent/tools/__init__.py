"""The main agent's own tools, one module per subject, every tool a plain function defined at import.

    catalog     the node types there are
    files       editing the conversation's files
    graph       committing the graph file, looking at the graph, generated node code
    execution   the current run: starting it, looking at it, pausing, stopping, messaging nodes
    memory      the conversation's memory

They are the main agent's because they work on what only it has (the runtime, the node types, the
conversation's memory) or speak of its work alone (the graph file, node code). It also takes the library's
tools, which any agent may take (emerge/tools_library/): agent.py gives it all of them, in one order. Each
module lists its tools in `TOOLS`. A tool's first parameter is the turn's context, `ctx: TurnContext[MainAgentDeps]`,
handed to it at every call: it reaches what it works on through `ctx.deps`, and the model never sees it
(agent/tool.py).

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
from emerge.graph.node import MAIN_AGENT_ID
from emerge.runtime.run import ENDED_STATUSES

if TYPE_CHECKING:
    from emerge.agent.memory import MemoryStore
    from emerge.agent.session import Session
    from emerge.graph.registry import NodeRegistry
    from emerge.runtime.service import RuntimeService


@dataclass(frozen=True, slots=True)
class MainAgentDeps:
    """What the main agent's tools act on: the `deps` of its turn contexts, one per conversation.

    It has what the library's tools read (`tools_library.LibraryDeps`: `session_dir`, `run_id`, `node_id`), so
    the main agent takes those tools too; the rest is for its own.
    """

    # The conversation's folder: the root of every path the tools take and hand out.
    session_dir: Path
    runtime: RuntimeService
    registry: NodeRegistry
    session: Session
    memory: MemoryStore
    # Per run, the commit refused last, as (graph version, digest of the file, replace): the same file is not
    # sent again unchanged.
    refused_commits: dict[str, tuple[int, str, tuple[str, ...]]] = field(default_factory=dict)

    @property
    def run_id(self) -> str:
        """The session's current run, which the robot, graph and execution tools act on."""
        run_id = self.session.current_run_id
        if run_id is None:
            raise ToolError("there is no run yet; start_run creates one")
        return run_id

    @property
    def node_id(self) -> str:
        """Who the main agent is when it acts on the robot: the id no node may take."""
        return MAIN_AGENT_ID

    def run_id_to_inspect(self) -> str:
        """The current run, which the runtime still holds, ended or not; for looking at it."""
        run_id = self.run_id
        if any(run.run_id == run_id for run in self.runtime.runs()):
            return run_id
        raise ToolError(f"run {run_id} has ended and is no longer held; start_run begins a new one")

    def run_id_to_change(self) -> str:
        """The current run, which must not have ended; for changing it."""
        run_id = self.run_id_to_inspect()
        status = next(run.status for run in self.runtime.runs() if run.run_id == run_id)
        if status in ENDED_STATUSES:
            raise ToolError(f"run {run_id} has ended ({status}); start_run begins a new one")
        return run_id
