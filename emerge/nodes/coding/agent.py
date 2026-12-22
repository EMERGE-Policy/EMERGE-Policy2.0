"""The coding agent: the persistent agent inside a `coding` node instance.

It is assembled from the shared agent modules, just like `RobotAgent` (`emerge/nodes/robot_agent/agent.py`),
with two differences suited to program authoring:

- **Read-only on the robot.** Its robot tools are `list_bodies`, `read_state`, `read_observation`,
  `locate_pixels` and `read_camera_geometry` (plus `compute`, `image_process`, `read_file`, `robot_agent`'s
  skills via `use_skill`, task memory, and its own program tools in `tools.py`). It holds no arm and never
  sends real actions.
- **Persistent conversation across requests.** One `CodingAgent` serves every request the node receives in
  order, keeping its `History` across turns so failure-driven revisions remember the earlier versions and
  diagnostics. Each request runs one turn that closes automatically as soon as `deliver_program` succeeds;
  if the model stops without delivering, the node sends back an explicit explanation so the requesting
  operating node never waits in vain.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import TYPE_CHECKING

from emerge.agent.context import Compactor, ContextBuilder, RequestBuilder
from emerge.agent.loop import AgentLoop
from emerge.agent.memory import TaskMemory, load_global_memory
from emerge.agent.messages import History
from emerge.agent.middleware import CompactionMiddleware, MiddlewareChain, PromptCacheKey
from emerge.agent.skills import SkillStore, make_use_skill_tool
from emerge.agent.state import TurnContext
from emerge.agent.tool import Toolset
from emerge.exceptions import NodeError, StopRequested
from emerge.graph.messages import NodeMessage
from emerge.graph.node import NodeContext
from emerge.models.types import Message
from emerge.nodes.coding import tools as coding_tools
from emerge.nodes.coding.programs import program_catalog
from emerge.nodes.coding.tools import CodingAgentDeps
from emerge.nodes.robot_agent.agent import SKILLS_DIR as ROBOT_SKILLS_DIR
from emerge.tools_library import compute, files, images
from emerge.tools_library import robot as library_robot
from emerge.tools_library.files import IMAGE_SUFFIXES, relative_path, resolve_path
from emerge.tools_library.memory import make_task_memory_tools

if TYPE_CHECKING:
    from emerge.nodes.coding.node import CodingNode

SYSTEM_PROMPT = Path(__file__).resolve().parent / "prompts" / "system.md"

# How often a turn checks whether the node is to stop, seconds.
_STOP_POLL = 0.2

# Read-only robot tools available to the coding agent (no hold, release, or send_action).
_READ_ONLY_ROBOT_TOOLS = (
    library_robot.list_bodies,
    library_robot.read_state,
    library_robot.read_observation,
    library_robot.locate_pixels,
    library_robot.read_camera_geometry,
)


class CodingAgent:
    """The persistent agent inside one `coding` node instance."""

    def __init__(self, node: NodeContext) -> None:
        self.node = node
        self.deps = CodingAgentDeps(node=node)
        self.history = History()
        self._bodies_shown = False
        use_skill = make_use_skill_tool(SkillStore(ROBOT_SKILLS_DIR))
        task_memory = TaskMemory(node.session_dir, agent_dir=node.artifacts_dir)
        tools = Toolset([
            *_READ_ONLY_ROBOT_TOOLS,
            files.read_file,
            images.image_process,
            compute.compute,
            *([use_skill] if use_skill is not None else []),
            *make_task_memory_tools(task_memory),
            *coding_tools.TOOLS,
        ])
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
            MiddlewareChain([
                PromptCacheKey(self.deps.cache_key),
                CompactionMiddleware(compactor, self.history, builder, callbacks=node.emitter),
            ]),
            callbacks=node.emitter,
        )

    async def handle_request(self, message: NodeMessage, request: CodingNode.Request) -> bool:
        """Process one request from a connected node; returns True if a program was delivered."""
        self.deps.active_sender = message.sender
        self.deps.active_seq = message.seq
        self.deps.delivered = False

        ctx = TurnContext.create(self.node.session_dir, deps=self.deps, run_id=self.node.run_id)
        prompt = await self._build_request_message(message, request, ctx)
        turn = asyncio.create_task(self.loop.run_turn(prompt, ctx, boundary_hook=self._at_boundary))
        while not turn.done():
            await asyncio.wait({turn}, timeout=_STOP_POLL)
            if not turn.done() and not await self.node.wait_for_run_permission():
                turn.cancel()
        if turn.cancelled():
            raise StopRequested("stop requested while the coding agent was at work")
        result = turn.result()

        if not self.deps.delivered:
            fallback = (
                f"Could not deliver a verified program for {request.body}.{request.arm} "
                f"({request.goal!r}). Last note: {result.text or 'turn ended without delivery'}"
            )
            try:
                await self.node.send_message(message.sender, text=fallback)
            except NodeError:
                pass
        return self.deps.delivered

    async def _build_request_message(
        self, message: NodeMessage, request: CodingNode.Request, ctx: TurnContext
    ) -> Message:
        """Assemble the user message for one incoming request, including live body context and images."""
        sections: list[str] = [
            f"[Program request from {message.sender}]\n"
            + json.dumps(request.model_dump(exclude_none=True), ensure_ascii=False, indent=2)
        ]
        if message.text.strip():
            sections.append(f"[Additional message]\n{message.text.strip()}")

        if not self._bodies_shown:
            bodies = await library_robot.list_bodies.invoke({}, ctx)
            sections.append(f"[The robot's bodies]\n{bodies.content}")
            self._bodies_shown = True

        existing = program_catalog(self.node.session_dir)
        if existing:
            sections.append("[Saved programs in this conversation]\n" + json.dumps(existing, ensure_ascii=False))

        images_list: list[str] = []
        state = await library_robot.read_state.invoke({"body": request.body}, ctx)
        observation = await library_robot.read_observation.invoke({"body": request.body}, ctx)
        sections.append(
            f"[Body {request.body} current snapshot]\nstate: {state.content}\nobservation: {observation.content}"
        )
        for path in observation.images:
            if path not in images_list:
                images_list.append(path)

        if request.image:
            try:
                resolved = resolve_path(self.node.session_dir, request.image)
                if resolved.is_file() and resolved.suffix.lower() in IMAGE_SUFFIXES:
                    shown = relative_path(self.node.session_dir, resolved)
                    if shown not in images_list:
                        images_list.append(shown)
            except Exception:  # invalid image path in request is left for the agent to report
                pass

        for ref in message.refs:
            folder = self.node.ref_dir(ref)
            if folder.is_dir():
                for path in sorted(folder.iterdir()):
                    if path.suffix.lower() in IMAGE_SUFFIXES:
                        shown = path.relative_to(self.node.session_dir).as_posix()
                        if shown not in images_list:
                            images_list.append(shown)

        return Message.user("\n\n".join(sections), images=images_list)

    async def _at_boundary(self, _: TurnContext) -> None:
        if not await self.node.wait_for_run_permission():
            raise StopRequested("stop requested")
        if self.deps.delivered and not self.history.awaiting_tool_results():
            self.loop.close_turn()
