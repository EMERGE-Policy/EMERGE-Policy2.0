"""The robot agent: the agent inside a `robot_agent` node, carrying out its task on the robot.

It is assembled from the agent modules, as the main agent is, in the node's own process, and works on its
task in one turn: it looks at the current frame, acts, checks how the action went and looks again, until it
calls finish.

- Preamble: prompts/system.md, then the workspace's global memory (agent/memory.py), the same for every
  instance. The turn's first message holds the task, headed `[Task from the main agent]`, as what the main
  agent sends later is headed `[Message from the main agent]`; then the robot's bodies, as list_bodies gives
  them, and the node's body as it is at the start, as read_state and read_observation give it, its images
  included: taken by the tools themselves, so the model reads them as it would its own calls, without spending
  calls on them.
- Tools: the library's robot tools, `use_skill` over its skills (skills/, agent/skills.py), the library's
  memory tools over its task memory, and its own (tools/). Every call gets an Operator (tools/programs.py):
  the node's context, the outcome finish records and programs delivered through connected authors.
- Task memory: in the instance's folder, `task_memory/`. It starts empty, as the instance starts over.
- History: held by the process alone. An instance runs once, and one that replaces it starts over. No limits
  of its own: a node that goes on too long is the main agent's to stop. Compaction keeps its requests short as
  it keeps every agent's (agent/context.py): its whole task is one turn, cut by steps.
- Its requests carry a cache key of their own, the conversation's id and the instance (`PromptCacheKey`,
  `NodeAgentDeps.cache_key`).
- Events go out through the node's emitter, so its replies, with their thinking, and its tool calls
  reach the trace, the node's log and the interface under the node.
- Between calls it holds while the node is paused, and takes in what reached the node. First, whenever the
  nodes connected to it changed, a note headed `[Connected to you]`: which ones are there, what each does,
  whether it has started, what a request to it holds, and for one that has ended, how it ended, in its own
  words (tools/nodes.py sends to them); the node's log shows it as input. Then the
  messages, in the order they were sent: the main agent's headed `[Message from the main agent]`, a connected
  node's headed `[From <node>]`, each with its data and the images its refs hold. Only once every tool result
  of the last reply is in: a request's results come first. A stop ends the turn wherever it is, not at the
  next call: a model call can outlast the stop timeout, after which the process is killed and the node never
  lets go of its arms.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from emerge.agent.context import Compactor, ContextBuilder, RequestBuilder
from emerge.agent.loop import AgentLoop
from emerge.agent.memory import TaskMemory, load_global_memory
from emerge.agent.messages import History
from emerge.agent.middleware import CompactionMiddleware, MiddlewareChain, PromptCacheKey
from emerge.agent.skills import SkillStore, make_use_skill_tool
from emerge.agent.state import TurnContext
from emerge.agent.tool import Toolset
from emerge.events import Event, EventType
from emerge.exceptions import NodeError, StopRequested, ToolError
from emerge.graph.node import MAIN_AGENT_ID, NodeContext, Outcome
from emerge.graph.messages import Peer
from emerge.models.types import Message
from emerge.nodes.robot_agent.tools import finish, main_agent, nodes, programs
from emerge.tools_library import robot as library_robot
from emerge.tools_library.files import IMAGE_SUFFIXES
from emerge.tools_library.memory import make_task_memory_tools

SYSTEM_PROMPT = Path(__file__).resolve().parent / "prompts" / "system.md"
SKILLS_DIR = Path(__file__).resolve().parent / "skills"

# How often a turn at work looks whether the node is to stop, in seconds.
_STOP_POLL = 0.2


class RobotAgent:
    """The agent of one `robot_agent` node instance."""

    def __init__(self, node: NodeContext) -> None:
        self.node = node
        self.deps = programs.Operator(node)
        self.history = History()
        # The connected nodes the last [Connected to you] note listed.
        self._peers: tuple[Peer, ...] = ()
        use_skill = make_use_skill_tool(SkillStore(SKILLS_DIR))
        task_memory = TaskMemory(node.session_dir, agent_dir=node.artifacts_dir)
        # The library's tools it takes and its own, in the order the model is shown them.
        tools = Toolset(
            [
                *library_robot.TOOLS,
                *([use_skill] if use_skill is not None else []),
                *make_task_memory_tools(task_memory),
                *nodes.TOOLS,
                programs.run_program,
                programs.request_revision,
                *main_agent.TOOLS,
                *finish.TOOLS,
            ]
        )
        context = ContextBuilder(
            [SYSTEM_PROMPT.read_text(encoding="utf-8")],
            global_memory=lambda: load_global_memory(node.config.memory_md, node.session_dir),
        )
        client = node.get_model_client()
        builder = RequestBuilder(context, self.history, tools.specs())
        compactor = Compactor(client, context, tools, node.config.agent.compaction, task_memory=task_memory)
        self.loop = AgentLoop(
            client,
            tools,
            builder,
            self.history,
            MiddlewareChain(
                [
                    PromptCacheKey(self.deps.cache_key),
                    CompactionMiddleware(compactor, self.history, builder, callbacks=node.emitter),
                ]
            ),
            callbacks=node.emitter,
        )

    async def run(self, body: str, task: str) -> Outcome:
        """Work on `task` with `body` until the agent calls finish, and return the outcome it recorded.

        Raises StopRequested once the node is to stop, and NodeError when the agent ends its turn without
        having called finish.
        """
        self.deps.body = body
        ctx = TurnContext.create(self.node.session_dir, deps=self.deps, run_id=self.node.run_id)
        bodies = await library_robot.list_bodies.invoke({}, ctx)
        state = await library_robot.read_state.invoke({"body": body}, ctx)
        observation = await library_robot.read_observation.invoke({"body": body}, ctx)
        first = Message.user(
            f"[Task from the main agent]\n{task}\n\n[The robot's bodies]\n{bodies.content}\n\n"
            f"[Your body {body} now]\nstate: {state.content}\nobservation: {observation.content}",
            images=observation.images,
        )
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
        """Before every model call and tool call: hold while paused, end on a stop, and take in what reached the
        node: a note on the nodes connected to it whenever they changed, then the messages, in the order sent."""
        if not await self.node.wait_for_run_permission():
            raise StopRequested("stop requested")
        if self.history.awaiting_tool_results():
            return
        peers = self.node.peers()
        if peers != self._peers:
            self._peers = peers
            lines = []
            for peer in peers:
                lines.append(f"- {peer.node} ({peer.type}): {peer.description}")
                if peer.state == "ended":
                    how = "without an outcome" if peer.outcome is None else f"with outcome {peer.outcome}"
                    lines.append(f"  ended {how}{f': {peer.reason}' if peer.reason else ''}; it takes nothing any more")
                    continue
                if peer.state == "pending":
                    lines.append("  not started yet: what you send it waits for it, and reaches it when it starts")
                lines.append(
                    "  takes no requests; send it text"
                    if peer.request is None
                    else f"  takes requests like this: {json.dumps(peer.request, ensure_ascii=False)}"
                )
            note = "[Connected to you]\n" + (
                "The nodes connected to you; send to one with send_to_node.\n" + "\n".join(lines)
                if peers
                else "No node is connected to you now."
            )
            self.history.append_messages_to_current_turn(Message.user(note))
            # Into the node's log as something the agent was told: a message has its own event there, a note none.
            await self.node.emitter.emit(
                Event(type=EventType.AGENT_MESSAGE, run_id=ctx.run_id, payload={"role": "user", "text": note})
            )
        for message in await self.node.take_messages():
            head = "[Message from the main agent]" if message.sender == MAIN_AGENT_ID else f"[From {message.sender}]"
            try:
                self.deps.receive(message)
            except ToolError as error:
                self.history.append_messages_to_current_turn(Message.user(f"{head}\nRejected program: {error}"))
                continue
            data = "" if message.data is None else "\n" + json.dumps(message.data, ensure_ascii=False)
            # The images its refs hold, named as the model reads images: relative to the conversation's folder.
            images = [
                path.relative_to(self.node.session_dir).as_posix()
                for ref in message.refs
                for path in sorted(self.node.ref_dir(ref).iterdir())
                if path.suffix.lower() in IMAGE_SUFFIXES
            ]
            self.history.append_messages_to_current_turn(Message.user(f"{head}\n{message.text}{data}", images=images))
