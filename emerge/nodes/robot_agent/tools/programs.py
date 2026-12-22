"""Invoking saved robot action programs inside a `robot_agent` node: `run_program` and `list_programs`.

A program delivered by a `coding` node (or saved earlier in this conversation under
`programs/<name>/v<version>.py`) runs in this node's own process, using the arms this node holds. It calls
no model and stops immediately when its own checks fail or when this node is stopped.
"""

from __future__ import annotations

import json
from typing import Any

from emerge.agent.state import TurnContext
from emerge.agent.tool import Tool, ToolResult, tool
from emerge.exceptions import NodeError, ToolError
from emerge.nodes.coding.programs import execute_program
from emerge.nodes.coding.tools import list_programs
from emerge.nodes.deps import NodeAgentDeps
from emerge.tools_library import rounded


def _run_program_old_result(arguments: dict[str, Any], text: str) -> str:
    """What stays of a `run_program` result once compaction clears it: program version, outcome, metrics
    and final arm poses."""
    data = json.loads(text)
    return json.dumps(
        {
            "program": data["program"],
            "version": data["version"],
            "ok": data["ok"],
            "reason": data["reason"],
            "metrics": data.get("metrics", {}),
            "step_count": len(data.get("steps", [])),
            "arms": data.get("arms", {}),
        },
        ensure_ascii=False,
    )


@tool(old_result=_run_program_old_result)
async def run_program(
    ctx: TurnContext[NodeAgentDeps],
    program: str,
    version: int | None = None,
    params: dict[str, Any] | None = None,
) -> ToolResult:
    """Run a saved robot action program (`programs/<program>/v<version>.py`) in this node's own process,
    driving the arms you hold through one contact-bounded segment in a single tool call.

    Inspect the dry-run preview image a `coding` node sent before running a newly delivered version. The
    program sends its actions directly to the robot, waits for each to finish, checks intermediate states,
    and returns whether it succeeded (`ok`), why (`reason`), numeric `metrics`, per-step execution records
    (`steps`), printed `stdout`, final arm states (`arms`) and selected camera images. If it fails, inspect
    the images and metrics: either continue step by step yourself, or send a follow-up request with
    `program`, `previous_version` and `failure_report` to a connected `coding` node so it can produce a
    fixed version.

    Args:
        program: The saved program's name, as `deliver_program` or `list_programs` names it.
        version: The version number to run; leave out for the latest saved version.
        params: Keyword parameters for the program's `run(robot, ...)` function, e.g. body, arm, target
            pixels or heights.
    """
    try:
        report = await execute_program(ctx.deps.node, program, version, params=params)
    except (FileNotFoundError, ValueError, NodeError) as e:
        raise ToolError(str(e)) from None
    payload = rounded(report.model_dump())
    return ToolResult(content=json.dumps(payload, ensure_ascii=False), images=report.images)


TOOLS: list[Tool] = [list_programs, run_program]
