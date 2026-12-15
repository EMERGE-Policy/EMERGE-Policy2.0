"""Programs received over a connection. Only their addressed robot agent may run them.

The agent holds exactly one idle arm throughout the segment. A trial directory is claimed before the
first dispatch, so a cancelled or interrupted call cannot silently replay its earlier movements.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Annotated, Literal

from pydantic import Field, ValidationError
from robot import RobotClient, body_names

from emerge.agent.state import TurnContext
from emerge.agent.tool import ToolResult, tool
from emerge.exceptions import StopRequested, ToolError
from emerge.graph.messages import NodeMessage, Ref
from emerge.nodes.coding.program import MAX_STEPS, Expectation, Name, Program, Reading, Sample, Trial, compile_steps, replay
from emerge.nodes.deps import NodeAgentDeps
from emerge.tools_library import robot as library


@dataclass(slots=True)
class Operator(NodeAgentDeps):
    """Only references observed in this operator's inbox are callable."""

    body: str = ""
    received: dict[tuple[str, str], tuple[Ref, Program]] = field(default_factory=dict)

    def receive(self, message: NodeMessage) -> None:
        """An unrelated attachment or a forwarded reference grants no execution capability."""
        if not any(p.node == message.sender and p.type == "coding" for p in self.node.peers()):
            return
        for ref in message.refs:
            if ref.producer != message.sender or ref.folder != "programs":
                continue
            program = self._read(ref)
            key = (ref.producer, program.request.name)
            previous = self.received.get(key)
            if previous is None or previous[1].version < program.version:
                self.received[key] = ref, program

    def _read(self, ref: Ref) -> Program:
        try:
            program = Program.model_validate_json((self.node.ref_dir(ref) / "program.json").read_bytes())
        except (ValidationError, OSError) as error:
            raise ToolError(f"unreadable program {ref.key!r}") from error
        if (program.key != ref.key or program.run != self.run_id or program.recipient != self.node_id
                or program.request.body != self.body or program.version != program.request.previous + 1):
            raise ToolError("delivery does not match its digest, run, operator, body or version")
        return program

    def lookup(self, author: str, name: str, version: int) -> Program:
        """Reject stale names and versions before reserving a trial."""
        received = self.received.get((author, name))
        if received is None or not any(p.node == author and p.type == "coding" for p in self.node.peers()):
            raise ToolError(f"no connected author delivered {name!r} from {author!r}")
        ref, reviewed = received
        program = self._read(ref)
        if program.digest != reviewed.digest:
            raise ToolError("the program changed after delivery")
        if program.version != version:
            raise ToolError(f"stale version of {name!r}, inspect v{program.version}")
        return program

    def trial_ref(self, program: Program) -> Ref:
        return Ref(producer=self.node_id, producer_instance=self.node.instance_id, folder="trials", key=program.key)


@tool(needs_approval=True)
async def run_program(
    ctx: TurnContext[Operator], author: str, name: Name, version: Annotated[int, Field(ge=1)], digest: str,
    accept_unverified: bool = False,
) -> ToolResult:
    """Run the latest reviewed delivery once, on your only held, idle arm at the preview tick. Check the
    source, parameters and preview before calling. Every action waits for its own result. Stops on the
    first failed action or measurement. Finished means only that these checks passed. Inspect the images
    to judge the actual task. A stale preview must be replaced, never silently retried.

    Args:
        author: The connected coding node that sent it.
        name: The program name.
        version: The version displayed in the delivery.
        digest: The twelve hexadecimal characters shown in the preview message.
        accept_unverified: Set true only after reviewing why a previous decision could not be checked.
    """
    deps = ctx.deps
    program = deps.lookup(author, name, version)
    if digest != program.digest[:12]:
        raise ToolError("digest does not match the reviewed program")
    if any(review.expectation == "missed" for review in program.reviews):
        raise ToolError("this delivery missed a requested decision")
    if any(review.expectation == "inconclusive" for review in program.reviews) and not accept_unverified:
        raise ToolError("inconclusive review, inspect the changed actions before authorizing an unverified attempt")
    body, arm = program.request.body, program.request.arm
    client = RobotClient(deps.session_dir, body, run=deps.run_id, node=deps.node_id)
    steps = compile_steps(program.source, program.request, set(client.read_body()["actions"]))
    folder = deps.node.ref_dir(deps.trial_ref(program))
    samples: list[Sample] = []
    before = program.before
    for step in steps:
        if not await deps.node.wait_for_run_permission():
            raise StopRequested("stop requested between program actions")
        idle = [(other, a) for other in body_names(deps.session_dir)
                for a in RobotClient(deps.session_dir, other, run=deps.run_id, node=deps.node_id).held_without_action()]
        if idle != [(body, arm)]:
            raise ToolError(f"hold only {arm!r} of {body!r} idle before executing a segment")
        if Reading.from_state(client.read_state(), arm) != before:
            raise ToolError("snapshot changed, inspect the current scene and request a new preview")
        if not samples:
            try:
                folder.mkdir(parents=True, exist_ok=False)
            except FileExistsError:
                raise ToolError("this delivery was already attempted, inspect the arm before requesting another") from None
        result = await library.send_action.invoke({"body": body, "actions": {arm: step.action}}, ctx)
        if result.is_error or result.content.startswith("sent, not started"):
            raise ToolError(result.content)
        ended = client.read_action(arm)
        if (not ended or ended["run"] != deps.run_id or ended["action_type"] != step.kind
                or ended["parameters"] != step.parameters or ended["status"] not in ("failed", "completed")):
            raise ToolError("the last action does not match the program, inspect it before continuing")
        after = Reading.from_state(client.read_state(), arm)
        if ended["status"] == "completed" and after.tick <= before.tick:
            raise ToolError("no later state for the completed action")
        samples.append(Sample(action=step.action, action_id=ended["id"], status=ended["status"],
                              result=ended["result"], after=after))
        trial = Trial(digest=program.digest, samples=samples)
        (folder / "trial.json").write_text(trial.model_dump_json(indent=2), encoding="utf-8")
        decision = replay(steps, samples)
        if decision.decision != "unobserved":
            break
        before = after
    report = {"name": name, "version": version, **decision.model_dump(), "sent": len(samples),
              "last": samples[-1].model_dump()}
    return ToolResult(content=json.dumps(report, ensure_ascii=False), images=result.images)


@tool
async def request_revision(
    ctx: TurnContext[Operator], author: str, name: Name, version: Annotated[int, Field(ge=1)],
    after: Annotated[int, Field(ge=1, le=MAX_STEPS)], expected: Literal["stop", "continue"], feedback: str
) -> str:
    """Send the actual trial and a correction request to the program's author. No movement. Never treat a
    different action's recorded outcome as a prediction. The revised preview will arrive as a message.
    To change poses or request a fresh preview without a trial use send_to_node with previous instead.

    Args:
        author: The connected coding node.
        name: The program you attempted.
        version: The version you attempted.
        after: The step whose recorded observation should change or preserve the next decision, counting from 1.
        expected: Whether the revision should stop on a failed check or continue after that observation.
        feedback: What went wrong and what the next version should decide at that observation.
    """
    deps = ctx.deps
    program = deps.lookup(author, name, version)
    ref = deps.trial_ref(program)
    path = deps.node.ref_dir(ref) / "trial.json"
    if not path.is_file():
        raise ToolError("no observed trial to review")
    check = Expectation(after=after, expected=expected)
    Trial.model_validate_json(path.read_bytes()).validate_for(program, check)
    request = program.request.model_dump(mode="json")
    request["previous"] = version
    request["check"] = check.model_dump()
    await deps.node.send_message(author, text=feedback, data=request, refs=[ref])
    return f"sent the trial of {name!r} v{version} to {author!r} for revision"
