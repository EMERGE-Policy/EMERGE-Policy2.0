"""What the tools of an agent inside a node act on: `NodeAgentDeps`, the same for every node type that runs one.

`robot_agent`'s agent and `verify`'s model both take it as the deps of their turn context: their own tools
record the outcome the node ends with in it, and the library's tools read the node's identity from it. The
cache key their requests carry (`PromptCacheKey`) is read from it too.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

    from emerge.graph.node import NodeContext, Outcome


@dataclass(slots=True)
class NodeAgentDeps:
    """What the tools of an agent inside a node act on: the deps of its turn context, one per node instance.

    It has what the library's tools read (`tools_library.LibraryDeps`: `session_dir`, `run_id`, `node_id`), its
    node's, so the agent takes those tools too.
    """

    node: NodeContext
    # The outcome the agent recorded last, with robot_agent's finish or verify's verdict; None until it records one.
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

    @property
    def cache_key(self) -> str:
        """The prompt cache key of the agent's requests, its own: the conversation's id and the node instance."""
        return f"{self.node.session_dir.name}/{self.node.instance_id}"
