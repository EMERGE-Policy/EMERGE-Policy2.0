"""The graph of the current run: commit the edited graph file, drop the edits, look at the graph,
and register generated node code.

The graph file `runs/<run_id>/graph.json` is the main agent's draft, edited with the file tools.
`commit_graph` hands it to the runtime, which works out what changed and checks it against the
node states of that moment. Patches stay a program interface (the interface, tests, reopening) and
are not offered here: one way to change the graph is enough. A commit that lets nodes act on the
environment needs the user's approval in the `ask` permission mode (agent/permissions.py).
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from emerge.agent.state import TurnContext
from emerge.agent.tool import Tool, tool
from emerge.agent.tools import MainAgentDeps
from emerge.exceptions import GraphValidationError, RegistryError, ToolError
from emerge.graph.registry import NodeRegistry
from emerge.graph.spec import loads_graph_spec
from emerge.graph.visualization import to_text
from emerge.runtime.mutations import GraphCommitResult, NodeFate
from emerge.storage.artifacts import code_path, list_generated_versions, write_generated_code
from emerge.tools_library.files import relative_path

_TYPE_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
# When a node a commit adds would start, as the user approving the commit reads it.
_WHEN_NODE_STARTS = {
    NodeFate.STARTED: "starts now",
    NodeFate.WAITING: "starts once its start condition holds",
    NodeFate.AFTER_OLD_INSTANCE: "starts once its old instance has stopped",
    NodeFate.NEVER: "can never start",
}


async def _commit_approval_text(ctx: TurnContext[MainAgentDeps], arguments: dict[str, Any]) -> str | None:
    """The nodes a commit would let act on the environment, for the user to approve; None when there are none.

    Those it adds and those it runs again as new instances: once committed they start by themselves, now or
    when their start conditions hold, so approving the commit is approving them. A commit that would be
    refused anyway needs no approval: it changes nothing.
    """
    if arguments["dry_run"]:
        return None
    deps = ctx.deps
    try:
        run_id = deps.run_id_to_change()
    except ToolError:
        return None
    text = _read_text_or_empty(deps.runtime.graph_file_status(run_id).path)
    result = await deps.runtime.commit_graph_file(run_id, replace=tuple(arguments["replace"] or ()), dry_run=True)
    if result.error is not None or not result.changed or _nodes_missing_description(result, text):
        return None
    nodes = loads_graph_spec(text).nodes
    lines = []
    for node_id in [*result.diff.nodes.added, *(record.node for record in result.diff.nodes.replaced)]:
        node = nodes.get(node_id)
        entry = deps.registry.find_entry(node.type, node.code) if node is not None else None
        if entry is not None and entry.acts_on_environment:
            starts = _WHEN_NODE_STARTS.get(result.fates.get(node_id), "")
            lines.append(f"- {node_id} ({node.type}): {node.description}" + (f"; {starts}" if starts else ""))
    return "Committing lets these nodes act on the environment:\n" + "\n".join(lines) if lines else None


@tool(needs_approval=_commit_approval_text)
async def commit_graph(ctx: TurnContext[MainAgentDeps], dry_run: bool = False, replace: list[str] | None = None) -> str:
    """Commit the current run's graph file, runs/<run_id>/graph.json, so the run follows it.

    The graph file is your draft of the whole graph; nothing runs from it until it is committed. To
    change the graph: read_file the file (again before every edit, since each commit rewrites it),
    change only what needs changing with edit_file (write_file for a large rewrite), then commit.
    When unsure what a commit would do, commit with dry_run first.

    The file, format emerge.graph-spec/v1:

        {
          "format": "emerge.graph-spec/v1",
          "graph_version": 3,
          "nodes": {
            "open_box": {
              "type": "robot_agent",
              "description": "open the box with the right body",
              "params": {"body": "right", "task": "Use right_arm. Take the lid off the box. Done when it is open."}
            },
            "put_cup": {
              "type": "robot_agent",
              "description": "put the cup into the open box with the left body",
              "params": {"body": "left", "task": "Use left_arm. The box is open: put the cup into it."},
              "start_when": {"any_of": [{"all_of": {"open_box": "success"}}]}
            },
            "look_at_box": {
              "type": "robot_agent",
              "description": "see where the lid and the box are after the lid did not come off",
              "params": {"body": "right", "task": "Do not move. Say where the box and its lid are now."},
              "start_when": {"any_of": [{"all_of": {"open_box": "failure"}}]}
            }
          }
        }

    put_cup waits for the right body to open the box; look_at_box runs instead when it could not.

    - type: a registered node type; params as its parameter schema says (describe_node_type).
    - description: one line saying what this instance does. Every node you add, and every node you
      give a new instance, needs one, or the commit is refused.
    - connected: the nodes this one is connected to. Two connected nodes can send each other messages,
      both ways, and no others can: an agent node asks a node working for it and hears back this way,
      and a node hands what it knows on to the node that carries on after it. A message to a node that
      has not started waits for it. A connection is written once, on either of the two nodes; a node
      you add can be connected to one that has ended, written on the new node, and then sees how that
      one ended.
    - start_when.any_of: alternative start conditions; each all_of maps source nodes to the outcome
      required of them, "*" for any outcome. Left out, the node starts as soon as it is committed;
      a condition that already holds fires at once too.
    - code (generated node types only): the code version the node runs; leave it out otherwise.
    - graph_version: leave it as the file says. A file written from an older version is refused.

    What a running graph allows:
    - Only nodes that never started can be removed. A node that started (running or ended) stays
      in the graph; stop it with stop_node instead.
    - Nodes that have ended stay in the file exactly as they are. Do not change or delete them;
      write what remains to be done as new nodes.
    - Changing the type, code version or params of a node that has started runs it again as a new
      instance, and replace does the same without changing anything else. A new instance starts
      from scratch: it does not carry on the old one's work.

    A commit that adds nodes acting on the environment, or runs such nodes again, may first wait for
    the user's approval; a declined commit changes nothing.

    Returns whether the file was committed, the new graph version, what changed and what each change
    reaches, and where every node that has not started stands: starts now, keeps waiting, can never
    start (recorded as skipped), or starts once its old instance has stopped. A refused commit leaves
    the file exactly as you wrote it: fix it in place, or do it another way (stop a node instead of
    removing it, add a node instead of changing an ended one); the same file is not taken again
    unchanged. When it was refused for being written from an older graph version, call reset_graph,
    read the file again and redo the edit.

    Args:
        dry_run: Only check the file and report what committing it would do; nothing changes.
        replace: Ids of nodes to run again as new instances although the file does not change them.
    """
    deps = ctx.deps
    runtime = deps.runtime
    run_id = deps.run_id_to_change()
    replaced = tuple(replace or ())
    path = runtime.graph_file_status(run_id).path
    text = _read_text_or_empty(path)
    key = (runtime.graph(run_id).version, _sha256_hex(text), replaced)
    refused = deps.refused_commits
    if not dry_run and refused.get(run_id) == key:
        return (
            "not committed: this is the same file that was refused a moment ago, at the same graph "
            "version. Change it according to that error first, or do it another way (stop_node, "
            "a new node, reset_graph)."
        )
    result = await runtime.commit_graph_file(run_id, replace=replaced, dry_run=True)
    missing = [] if result.error else _nodes_missing_description(result, text)
    if missing:
        if not dry_run:
            refused[run_id] = key
        return (
            f"not committed: new and replaced nodes need a description saying what they do; empty for: "
            f"{', '.join(missing)}. The file was not changed; add the descriptions and commit again."
        )
    if not dry_run and result.error is None and result.changed:
        result = await runtime.commit_graph_file(run_id, replace=replaced)
    report = result.describe()
    if result.error is not None:
        if not dry_run:
            refused[run_id] = key
        if result.error_kind == "stale":
            return f"{report}\nThe file was not changed. Call reset_graph, read the file again and redo the edit."
        return f"{report}\nThe file was left exactly as you wrote it; fix it in place and commit again."
    refused.pop(run_id, None)
    if result.committed:
        report += f"\nThe graph file was rewritten at version {result.version}; read it again before the next edit."
    return report


@tool
async def reset_graph(ctx: TurnContext[MainAgentDeps]) -> str:
    """Drop every uncommitted edit: the current run's graph file is written again from the running
    graph.

    Use it when a commit was refused because the file was written from an older graph version, or to
    throw a draft away; then read the file again and redo the edit.
    """
    deps = ctx.deps
    run_id = deps.run_id_to_change()
    status = await deps.runtime.reset_graph_file(run_id)
    deps.refused_commits.pop(run_id, None)
    return f"{relative_path(deps.session_dir, status.path)} now holds graph version {status.current_version}, with no uncommitted edits."


@tool
async def show_graph(ctx: TurnContext[MainAgentDeps]) -> str:
    """The current run's graph as it runs: every node with its type, instance, state or outcome and
    description, the nodes it is connected to, its start conditions and the instances it replaced; which
    nodes act on the environment; and whether the graph file holds uncommitted edits.

    The graph file only describes structure; this shows where each node stands. Look here before
    changing a node, to see what is connected to it and what waits for it.
    """
    deps = ctx.deps
    run_id = deps.run_id_to_inspect()
    report = await deps.runtime.status(run_id)
    states = {node.node_id: node.state for node in report.nodes}
    outcomes = {node.node_id: node.outcome for node in report.nodes if node.outcome is not None}
    lines = [f"run {run_id}: {report.run.status}", to_text(deps.runtime.graph(run_id), states, outcomes)]
    acts_on_environment = [node.node_id for node in report.nodes if node.acts_on_environment]
    if acts_on_environment:
        lines.append(f"act on the environment: {', '.join(acts_on_environment)}")
    status = report.graph_file
    if status.has_changes:
        stale = " written from an older version; reset_graph before editing again," if status.stale else ""
        lines.append(f"graph file {relative_path(deps.session_dir, status.path)}: uncommitted edits,{stale} commit_graph to apply them")
    else:
        lines.append(f"graph file {relative_path(deps.session_dir, status.path)}: same as the running graph")
    return "\n".join(lines)


@tool
def register_node_code(ctx: TurnContext[MainAgentDeps], name: str, source: str) -> str:
    """Save Python code for a new node type, or a new version of one you generated, and register it so
    graphs can use it.

    The module holds exactly one node class, registered under name: its class attribute `name` must
    equal it. It is saved as code/<name>/v<N>.py with the next version number, chosen for you. A node
    that acts on the environment must declare acts_on_environment = True. To run an existing node on
    the new code, set its "code" in the graph file to the version returned here and commit; nodes on
    older versions keep theirs.

    Args:
        name: The node type's name: a letter, then letters, digits and underscores.
        source: The whole Python module.
    """
    deps = ctx.deps
    if not _TYPE_NAME.match(name):
        raise ToolError(f"type name {name!r} must start with a letter and hold only letters, digits and underscores")
    version = _next_code_version(deps, name)
    path = write_generated_code(deps.session_dir, name, version, source)
    try:
        # A trial registration first, in a registry of its own, so a file declaring other names
        # never reaches the real catalog.
        entries = NodeRegistry().register_from_file(path, version)
        names = sorted(entry.name for entry in entries)
        if names != [name]:
            raise ToolError(f"the file must declare exactly one node type named {name!r}; it declares {names}")
        entry = next(entry for entry in deps.registry.register_from_file(path, version) if entry.name == name)
    except (ToolError, RegistryError, GraphValidationError) as e:
        path.unlink(missing_ok=True)
        raise ToolError(f"not registered: {e}") from None
    except Exception as e:
        path.unlink(missing_ok=True)
        raise ToolError(f"not registered: {type(e).__name__}: {e}") from None
    requests = "takes requests from the nodes connected to it" if entry.request_schema else "takes no requests"
    return (
        f"registered {name} version {version} from {relative_path(deps.session_dir, path)}: "
        f"outcomes {', '.join(entry.outcomes)}; {requests}; "
        f"{'acts on the environment' if entry.acts_on_environment else 'does not act on the environment'}. In graph.json write \"type\": \"{name}\" "
        f"(and \"code\": \"{version}\" to move an existing node onto this version)."
    )


TOOLS: list[Tool] = [commit_graph, reset_graph, show_graph, register_node_code]


def _nodes_missing_description(result: GraphCommitResult, text: str) -> list[str]:
    """New nodes and nodes getting a new instance whose description in the file is empty."""
    ids = [*result.diff.nodes.added, *(record.node for record in result.diff.nodes.replaced)]
    if not ids:
        return []
    try:
        nodes = loads_graph_spec(text).nodes
    except GraphValidationError:
        return []
    return [node_id for node_id in ids if node_id in nodes and not nodes[node_id].description.strip()]


def _next_code_version(deps: MainAgentDeps, name: str) -> str:
    """One above every version written or registered under `name`, so no version names two codes."""
    known = (*list_generated_versions(deps.session_dir, name), *deps.registry.versions(name))
    numbers = [int(v) for v in known if v.isdigit()]
    version = str(max(numbers, default=0) + 1)
    while code_path(deps.session_dir, name, version).exists():
        version = str(int(version) + 1)
    return version


def _read_text_or_empty(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError:
        return ""


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
