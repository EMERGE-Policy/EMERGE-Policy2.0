"""The robot agent's own tools, one module per subject, and what they act on: `RobotAgentDeps`.

    finish         ending the task with its outcome
    grasp_preview  showing a target grasp pose on a camera snapshot
    main_agent     asking the main agent, and reporting to it

A tool's first parameter is the turn's context, `ctx: TurnContext[RobotAgentDeps]`, and its docstring is all
the model is told about it (agent/tool.py). With its own tools the agent takes the library's robot tools
(emerge/tools_library/robot.py) and the `use_skill` made over its skills when it starts (agent/skills.py):
agent.py gives it all of them, in one order.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

    from emerge.graph.node import NodeContext, Outcome


@dataclass(slots=True)
class RobotAgentDeps:
    """What the robot agent's tools act on: the deps of its turn context, one per node instance.

    It has what the library's tools read (`tools_library.LibraryDeps`: `session_dir`, `run_id`, `node_id`), its
    node's, so the agent takes those tools too.
    """

    node: NodeContext
    # The outcome finish recorded last; None until the agent calls it.
    outcome: Outcome | None = None

    @property
    def session_dir(self) -> Path:
        """The conversation's folder."""
        return self.node.session_dir

    @property
    def run_id(self) -> str:
        """The run the node belongs to: the agent acts on the robot in it."""
        return self.node.run_id

    @property
    def node_id(self) -> str:
        """The node: the robot names it as the holder of the arms the agent holds."""
        return self.node.node_id
