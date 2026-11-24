"""What the main agent can build with: the registered node types."""

from __future__ import annotations

import json

from emerge.agent.state import TurnContext
from emerge.agent.tool import Tool, tool
from emerge.agent.tools import MainAgentDeps
from emerge.exceptions import ToolError
from emerge.graph.registry import NodeEntry


@tool
def list_node_types(ctx: TurnContext[MainAgentDeps]) -> str:
    """List every node type that can be placed in a graph: what it does, the outcomes it can end with,
    its input and output ports with their type tags, whether it acts on the environment, and whether it
    is code generated in this conversation.

    Look a type up with describe_node_type before relying on its parameters or outcomes.
    """
    return "\n".join(_node_type_summary(entry) for entry in ctx.deps.registry.catalog())


@tool
def describe_node_type(ctx: TurnContext[MainAgentDeps], name: str, version: str | None = None) -> str:
    """Everything about one node type: what it does, its input and output ports with their type tags,
    its parameter schema, the outcomes it can end with, whether it acts on the environment, what it
    reads directly, and where its code comes from.

    Outcomes differ from type to type: look them up here before drawing a start condition on a node of
    this type. Data subscriptions join ports with the same type tag.

    Args:
        name: The node type name, as list_node_types shows it.
        version: A generated type's code version; leave out for the current one.
    """
    registry = ctx.deps.registry
    entry = registry.find_entry(name, version)
    if entry is None:
        known = ", ".join(registry.names())
        raise ToolError(f"no node type {name!r}{f' version {version!r}' if version else ''}; registered: {known}")
    data = entry.to_dict()
    versions = registry.versions(name)
    if versions:
        data["generated_versions"] = list(versions)
    return json.dumps(data, ensure_ascii=False, indent=2)


TOOLS: list[Tool] = [list_node_types, describe_node_type]


def _node_type_summary(entry: NodeEntry) -> str:
    parts = [f"{entry.name}: {entry.description or '(no description)'}"]
    parts.append(f"outcomes: {', '.join(entry.outcomes)}")
    if entry.inputs:
        parts.append("inputs: " + ", ".join(f"{port.name} ({port.type_tag})" for port in entry.inputs))
    if entry.outputs:
        parts.append("outputs: " + ", ".join(f"{port.name} ({port.type_tag})" for port in entry.outputs))
    if entry.acts_on_environment:
        parts.append("ACTS ON THE ENVIRONMENT")
    if entry.version is not None:
        parts.append(f"generated code, version {entry.version}")
    return "- " + "; ".join(parts)
