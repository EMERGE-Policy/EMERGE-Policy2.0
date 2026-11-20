"""What the main agent can build with: the registered node types, and the workspace's skills."""

from __future__ import annotations

import json
from collections.abc import Sequence

from emerge.agent.skills import Skill
from emerge.agent.state import RunContext
from emerge.agent.tool import Tool, tool
from emerge.agent.tools import ToolContext
from emerge.exceptions import ToolError
from emerge.graph.registry import NodeEntry


@tool
def list_node_types(ctx: RunContext[ToolContext]) -> str:
    """List every node type that can be placed in a graph: what it does, the outcomes it can end with,
    its input and output ports with their type tags, whether it acts on the environment, and whether it
    is code generated in this conversation.

    Look a type up with describe_node_type before relying on its parameters or outcomes.
    """
    entries = ctx.deps.registry.catalog()
    if not entries:
        return "No node types are registered."
    return "\n".join(_line(entry) for entry in entries)


@tool
def describe_node_type(ctx: RunContext[ToolContext], name: str, version: str | None = None) -> str:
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
        known = ", ".join(registry.names()) or "none"
        raise ToolError(f"no node type {name!r}{f' version {version!r}' if version else ''}; registered: {known}")
    data = entry.to_dict()
    versions = registry.versions(name)
    if versions:
        data["generated_versions"] = list(versions)
    return json.dumps(data, ensure_ascii=False, indent=2)


TOOLS: list[Tool] = [list_node_types, describe_node_type]


def use_skill_tool(skills: Sequence[Skill]) -> Tool | None:
    """The tool that loads a skill of the workspace, its description listing them; None when there are none.

    Made when the main agent starts, not at import: the skills it offers are the workspace's.
    """
    if not skills:
        return None
    listing = "; ".join(f"{skill.name}: {skill.description}" for skill in skills)

    @tool(
        description=(
            "Load a skill of this workspace: a written procedure for a recurring situation. Load one when its "
            f"description matches what you are about to do, then follow it. Available: {listing}"
        )
    )
    def use_skill(ctx: RunContext[ToolContext], name: str) -> str:
        """Args:
        name: The skill's name.
        """
        skill = ctx.deps.skills.get(name)
        if skill is None:
            raise ToolError(f"no skill {name!r}; available: {', '.join(s.name for s in skills)}")
        return f"Skill {skill.name}:\n\n{skill.body}"

    return use_skill


def _line(entry: NodeEntry) -> str:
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
