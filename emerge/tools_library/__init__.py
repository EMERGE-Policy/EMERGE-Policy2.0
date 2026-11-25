"""The tools library: tools any agent may take, the main agent and agent nodes alike.

    robot     the conversation's robot: its bodies, what they show, acting on them
    files     finding, searching and reading the conversation's files
    images    cropping, zooming, annotating and putting side by side the conversation's images
    compute   computing with the numbers, vectors and matrices an agent gives, frames included
    memory    the agent's task memory: adding to it, editing it, deleting from it

A tool belongs here when it needs nothing of the agent calling it but `LibraryDeps` (the conversation's
folder, the run the agent acts in, the node it is), or, as the memory tools, what the agent hands the
function that makes them (its own task memory), and what it says holds for any agent: its docstring and
errors never name a tool only one agent has. What holds for one agent alone, that there is no run yet say,
that agent's deps or tools say. Any other tool is one agent's own and lives with it: the main agent's are in
emerge/agent/tools/, the robot agent's in emerge/nodes/robot_agent/tools/. Each agent takes the library tools
it wants along with its own, the main agent in agent/agent.py, the robot agent in nodes/robot_agent/agent.py.

Every agent's deps have the three under the same names: the main agent's `MainAgentDeps`, whose node is
`main_agent`, and the robot agent's `RobotAgentDeps`, which takes them from its node. Nothing here imports
the runtime, the graph or storage: agent nodes load the library in their own processes.
"""

from pathlib import Path
from typing import Protocol


class LibraryDeps(Protocol):
    """What the library's tools read from `ctx.deps`: where the agent works and who it is."""

    @property
    def session_dir(self) -> Path:
        """The conversation's folder, sessions/<session_id>/: every path a library tool takes or gives is in it."""
        ...

    @property
    def run_id(self) -> str:
        """The run the agent acts in. Only acting on the robot reads it; an agent with none raises `ToolError`."""
        ...

    @property
    def node_id(self) -> str:
        """The node the agent acts as: the robot names it as the holder of an arm it holds, and the images it makes
        are filed under it."""
        ...
