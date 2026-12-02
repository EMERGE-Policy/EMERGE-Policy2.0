"""The robot agent: the agent inside a `robot_agent` node, carrying out its task on the robot.

It is assembled from the agent modules, as the main agent is, in the node's own process, and works on its
task in one turn: it looks at the current frame, acts, checks how the action went and looks again, until it
calls finish.

- Preamble: prompts/system.md, then the workspace's global memory (agent/memory.py), the same for every
  instance. The task is the turn's first message, headed `[Task from the main agent]`, as what the main
  agent sends later is headed `[Message from the main agent]`.
- Tools: the library's robot tools, `use_skill` over its skills (skills/, agent/skills.py), the library's
  memory tools over its task memory, and its own (tools/). Every call gets `RobotAgentDeps`: the node's
  context, and the outcome finish records.
- Task memory: in the instance's folder, `task_memory/`. It starts empty, as the instance starts over.
- History: held by the process alone. An instance runs once, and one that replaces it starts over. No limits
  of its own: a node that goes on too long is the main agent's to stop.
- Its requests carry only its most recent images, as the main agent's do: `RecentImages` with the
  workspace's `agent.max_images` and `keep_images`; the older ones go as lines naming their files. Those of
  the preamble, the global memory's, are sent with every request.
- Events go out through the node's emitter, so its replies, with their thinking, and its tool calls
  reach the trace, the node's log and the interface under the node.
- Between calls it holds while the node is paused, and takes in what the main agent sent the node. A stop
  ends the turn wherever it is, not at the next call: a model call can outlast the stop timeout, after
  which the process is killed and the node never lets go of its arms.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from emerge.agent.context import ContextBuilder, RequestBuilder
from emerge.agent.loop import AgentLoop
from emerge.agent.memory import TaskMemory, load_global_memory
from emerge.agent.messages import History
from emerge.agent.middleware import MiddlewareChain, RecentImages
from emerge.agent.skills import SkillStore, make_use_skill_tool
from emerge.agent.state import TurnContext
from emerge.agent.tool import Toolset
from emerge.exceptions import NodeError, StopRequested
from emerge.graph.node import NodeContext, Outcome
from emerge.models.types import Message
from emerge.nodes.robot_agent.tools import RobotAgentDeps, finish, grasp_preview, main_agent
from emerge.tools_library import robot as library_robot
from emerge.tools_library.memory import make_task_memory_tools

SYSTEM_PROMPT = Path(__file__).resolve().parent / "prompts" / "system.md"
SKILLS_DIR = Path(__file__).resolve().parent / "skills"

# How often a turn at work looks whether the node is to stop, in seconds.
_STOP_POLL = 0.2


class RobotAgent:
    """The agent of one `robot_agent` node instance."""

    def __init__(self, node: NodeContext) -> None:
        self.node = node
        self.deps = RobotAgentDeps(node)
        self.history = History()
        use_skill = make_use_skill_tool(SkillStore(SKILLS_DIR))
        # The library's tools it takes and its own, in the order the model is shown them.
        tools = Toolset(
            [
                *library_robot.TOOLS,
                *grasp_preview.TOOLS,
                *([use_skill] if use_skill is not None else []),
                *make_task_memory_tools(TaskMemory(node.session_dir, agent_dir=node.artifacts_dir)),
                *main_agent.TOOLS,
                *finish.TOOLS,
            ]
        )
        context = ContextBuilder(
            [SYSTEM_PROMPT.read_text(encoding="utf-8")],
            global_memory=lambda: load_global_memory(node.config.memory_md, node.session_dir),
        )
        self.loop = AgentLoop(
            node.get_model_client(),
            tools,
            RequestBuilder(context, self.history, tools.specs()),
            self.history,
            MiddlewareChain([RecentImages(limit=node.config.agent.max_images, keep=node.config.agent.keep_images)]),
            callbacks=node.emitter,
        )

    async def run(self, task: str) -> Outcome:
        """Work on `task` until the agent calls finish, and return the outcome it recorded.

        Raises StopRequested once the node is to stop, and NodeError when the agent ends its turn without
        having called finish.
        """
        ctx = TurnContext.create(self.node.session_dir, deps=self.deps, run_id=self.node.run_id)
        first = f"[Task from the main agent]\n{task}"
        turn = asyncio.create_task(self.loop.run_turn(first, ctx, boundary_hook=self._at_boundary))
        # A stop cancels the turn wherever it is, a model call included, instead of waiting for its next boundary.
        while not turn.done():
            await asyncio.wait({turn}, timeout=_STOP_POLL)
            if not turn.done() and not await self.node.wait_for_run_permission():
                turn.cancel()
        if turn.cancelled():
            raise StopRequested("stop requested while the agent was at work")
        result = turn.result()
        if self.deps.outcome is None:
            raise NodeError(f"the agent ended its turn without calling finish; its last words: {result.text!r}")
        return self.deps.outcome

    async def _at_boundary(self, ctx: TurnContext) -> None:
        """Before every model call and tool call: hold while paused, end on a stop, and take in what the main
        agent sent."""
        if not await self.node.wait_for_run_permission():
            raise StopRequested("stop requested")
        if self.history.awaiting_tool_results():
            return
        for message in await self.node.take_main_agent_messages():
            data = "" if message.data is None else "\n" + json.dumps(message.data, ensure_ascii=False)
            text = f"[Message from the main agent]\n{message.text}{data}"
            self.history.append_messages_to_current_turn(Message.user(text))
