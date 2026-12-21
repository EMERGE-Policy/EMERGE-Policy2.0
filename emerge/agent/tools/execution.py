"""Running the graph: start a run, look at it, pause, resume, stop, end it, message a node.

A session has one current run at a time; every tool here acts on it. There is no tool that waits
for nodes: what happens in the run arrives as notifications (agent/inbox.py), and the run summary
in the context shows every node's state.
"""

from __future__ import annotations

import json
from typing import Any

from emerge.agent.state import TurnContext
from emerge.agent.tool import Tool, tool
from emerge.agent.tools import MainAgentDeps
from emerge.exceptions import RuntimeControlError, ToolError
from emerge.graph.graph import Graph
from emerge.runtime.run import ENDED_STATUSES
from emerge.runtime.service import NodeView
from emerge.tools_library.files import relative_path


@tool
async def start_run(ctx: TurnContext[MainAgentDeps]) -> str:
    """Start a new run with an empty graph; it becomes the current run, which the run and graph tools
    act on.

    A conversation has one current run at a time: end the current one with end_run before starting
    another. Then draw the graph in the file the result names and commit it with commit_graph.
    """
    deps = ctx.deps
    runtime = deps.runtime
    current = deps.session.current_run_id
    if current is not None and any(run.run_id == current and run.status not in ENDED_STATUSES for run in runtime.runs()):
        raise ToolError(f"run {current} is still open; end_run first, or keep drawing in it")
    run = await runtime.start_run(Graph())
    deps.session.current_run_id = run.run_id
    relative = relative_path(deps.session_dir, runtime.graph_file_status(run.run_id).path)
    return (
        f"started run {run.run_id}; its graph is empty. Read {relative}, draw the nodes, connections and "
        "start conditions in it, then commit_graph (dry_run first if unsure)."
    )


@tool
async def run_status(ctx: TurnContext[MainAgentDeps]) -> str:
    """The current run at a glance: its status and graph version, every node with its type, instance,
    state, outcome and reason or error, and whether the graph file holds uncommitted edits.

    Use node_detail for one node in depth, and show_graph for how the nodes are connected and wait on each
    other.
    """
    deps = ctx.deps
    report = await deps.runtime.status(deps.run_id_to_inspect())
    run = report.run
    lines = [f"run {run.run_id}: {run.status}{' (whole run paused)' if run.paused else ''}, graph version {run.graph_version}"]
    lines += [f"- {_node_status_summary(node)}" for node in report.nodes] or ["(no nodes yet)"]
    status = report.graph_file
    lines.append(
        f"graph file {relative_path(deps.session_dir, status.path)}: "
        + ("uncommitted edits (commit_graph applies them)" if status.has_changes else "same as the running graph")
    )
    return "\n".join(lines)


@tool
async def node_detail(ctx: TurnContext[MainAgentDeps], node_id: str) -> str:
    """One node of the current run in depth: its instance, state, outcome and reason, last error, its
    latest status snapshot (what it says it is doing now), its artifact directory, earlier instances, its
    parameters and code version.

    Args:
        node_id: The node's id in the graph.
    """
    deps = ctx.deps
    try:
        detail = await deps.runtime.node_detail(deps.run_id_to_inspect(), node_id)
    except RuntimeControlError as e:
        raise ToolError(str(e)) from None
    data: dict[str, Any] = detail.model_dump(mode="json", exclude={"instances"})
    data["earlier_instances"] = [
        record.model_dump(mode="json", include={"instance_id", "state", "outcome", "reason", "error"})
        for record in detail.instances
        if record.instance_id != detail.node.instance_id
    ]
    return json.dumps(data, ensure_ascii=False, indent=2)


@tool
async def pause(ctx: TurnContext[MainAgentDeps], node_id: str | None = None) -> str:
    """Pause one node, or the whole run, until resume. A paused node stops at its next checkpoint and
    waits there; while the whole run is paused, nodes that start meanwhile start paused.

    Args:
        node_id: The node to pause; leave out to pause the whole run.
    """
    return await _pause_resume_or_stop(ctx.deps, "pause", node_id)


@tool
async def resume(ctx: TurnContext[MainAgentDeps], node_id: str | None = None) -> str:
    """Resume one paused node, or the whole run.

    Args:
        node_id: The node to resume; leave out to resume the whole run.
    """
    return await _pause_resume_or_stop(ctx.deps, "resume", node_id)


@tool
async def stop_node(ctx: TurnContext[MainAgentDeps], node_id: str) -> str:
    """Stop one node for good. It ends as stopped and stays in the graph. A stopped node satisfies no
    start condition, so nodes waiting only on it can never start. A node that has not started yet can
    instead be removed from the graph file and committed.

    Args:
        node_id: The node to stop.
    """
    return await _pause_resume_or_stop(ctx.deps, "stop", node_id)


@tool
async def end_run(ctx: TurnContext[MainAgentDeps], stopped: bool = False) -> str:
    """End the current run for good; nodes still running are stopped. Do it when the task is done, or
    with stopped when giving it up. The ended run keeps its graph, the record of how the task went.

    Args:
        stopped: True when abandoning the task rather than finishing it: the run then ends as stopped.
    """
    deps = ctx.deps
    run_id = deps.run_id_to_change()
    try:
        run = await (deps.runtime.stop(run_id) if stopped else deps.runtime.end_run(run_id))
    except RuntimeControlError as e:
        raise ToolError(str(e)) from None
    return f"run {run_id} ended as {run.status} at graph version {run.graph_version}"


@tool
async def send_to_node(
    ctx: TurnContext[MainAgentDeps],
    node_id: str,
    text: str,
    data: dict[str, Any] | None = None,
    tick: int | None = None,
) -> str:
    """Send a message to a node of the current run. Whether and how the node reads it is up to its
    type; this only reports whether it was delivered, or queued for a node that has not started yet. A
    node that takes requests (describe_node_type shows them) takes them only from the nodes connected
    to it, so a message to it is refused.

    Args:
        node_id: The node to send to.
        text: The message.
        data: Optional small JSON data for the node; content such as images stays in files and is
            referred to by path.
        tick: Optional robot observation tick this message is about, taken from a snapshot or a previous
            message. It is not the delivery time; leave it out when the message is not about one.
    """
    deps = ctx.deps
    try:
        delivery = await deps.runtime.send_to_node(
            deps.run_id_to_change(), node_id, text=text, data=data, tick=tick
        )
    except RuntimeControlError as e:
        raise ToolError(f"not delivered: {e}") from None
    if delivery.queued:
        return f"queued for {node_id} ({delivery.instance_id}): it has not started yet and gets the message when it does"
    return f"delivered to {node_id} ({delivery.instance_id}) as message {delivery.seq}"


TOOLS: list[Tool] = [start_run, run_status, node_detail, pause, resume, stop_node, end_run, send_to_node]


async def _pause_resume_or_stop(deps: MainAgentDeps, action: str, node_id: str | None) -> str:
    run_id = deps.run_id_to_change()
    call = {"pause": deps.runtime.pause, "resume": deps.runtime.resume, "stop": deps.runtime.stop}[action]
    try:
        result = await call(run_id, node_id)
    except RuntimeControlError as e:
        raise ToolError(str(e)) from None
    if node_id is None:
        return f"run {run_id} is now {result.status}"
    return f"{node_id} is now {result.state}"


def _node_status_summary(node: NodeView) -> str:
    parts = [f"{node.node_id} ({node.type}, {node.instance_id}): {node.state}"]
    if node.outcome is not None:
        parts.append(f"outcome {node.outcome}" + (f" ({node.reason})" if node.reason else ""))
    if node.error:
        parts.append(f"error: {node.error}")
    if node.acts_on_environment:
        parts.append("acts on the environment")
    if node.description:
        parts.append(f"about: {node.description}")
    return "; ".join(parts)
