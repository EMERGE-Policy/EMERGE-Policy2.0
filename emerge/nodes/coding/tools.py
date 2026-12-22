"""Tools for the `coding` node agent: inspecting, writing, dry-running and delivering robot action programs.

`list_programs` accepts `TurnContext[NodeAgentDeps]` so both `coding` and `robot_agent` share the same
tool definition. The authoring and delivery tools (`read_program`, `write_program`, `dry_run_program`,
`deliver_program`) act on `CodingAgentDeps`, which extends `NodeAgentDeps` with the active request being
answered.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from typing import Any

from emerge.agent.state import TurnContext
from emerge.agent.tool import Tool, ToolResult, tool
from emerge.exceptions import NodeError, ToolError
from emerge.graph.messages import Ref
from emerge.nodes.coding.preview import render_dry_run_preview
from emerge.nodes.coding.programs import (
    dry_run_program as run_dry_run,
    program_catalog,
    read_program_record,
    record_dry_run,
    save_program,
)
from emerge.nodes.deps import NodeAgentDeps
from emerge.tools_library import rounded
from emerge.tools_library.files import relative_path


@dataclass(slots=True)
class CodingAgentDeps(NodeAgentDeps):
    """Deps of a `coding` node's agent: `NodeAgentDeps` plus state for the request currently being answered."""

    active_sender: str | None = None
    active_seq: int | None = None
    delivered: bool = False
    delivered_count: int = 0
    dry_run_counter: int = 0


@tool
def list_programs(ctx: TurnContext[NodeAgentDeps]) -> dict[str, Any]:
    """List every robot action program saved in this conversation (`programs/<name>/v<N>.py`), with each
    version's summary, parameter signature, and whether its latest dry run passed.

    Programs stay in the conversation folder across stages, so you can reuse or revise an existing program
    instead of writing one from scratch.
    """
    return {"programs": program_catalog(ctx.deps.session_dir)}


@tool
def read_program(
    ctx: TurnContext[CodingAgentDeps], name: str, version: int | None = None
) -> dict[str, Any]:
    """Read the source code, parameter signature, static warnings, and latest dry-run report of a saved
    robot action program.

    Args:
        name: The program's name, as `list_programs` lists it.
        version: The version number to read; leave out for the latest version.
    """
    try:
        meta, source, path = read_program_record(ctx.deps.session_dir, name, version)
    except (FileNotFoundError, ValueError) as e:
        raise ToolError(str(e)) from None
    return {
        "name": meta.name,
        "version": meta.version,
        "path": relative_path(ctx.deps.session_dir, path),
        "summary": meta.summary,
        "params": [param.model_dump() for param in meta.params],
        "warnings": meta.warnings,
        "dry_run": None if meta.dry_run is None else meta.dry_run.model_dump(),
        "source": source,
    }


@tool
def write_program(
    ctx: TurnContext[CodingAgentDeps], name: str, source: str, summary: str
) -> dict[str, Any]:
    """Check a Python robot action program and save it as the next immutable version `programs/<name>/v<N>.py`.

    Static checks run before saving: valid syntax, allowed imports only (math, numpy, json, statistics,
    typing, dataclasses, collections, itertools, functools), no forbidden built-ins (eval, exec, open, ...),
    a top-level `async def run(robot, ...)` entry point with named parameters (no *args/**kwargs), and every
    `robot.send_action(...)` call awaited. If any check fails, nothing is saved and the errors are returned so
    you can fix them immediately.

    Inside the program, `np`, `math`, `pose_matrix`, `matrix_pose`, `pose_to_body`, `pose_to_world` and
    `ProgramResult` are pre-populated. The `robot` argument provides `list_bodies()`, `read_body(body)`,
    `read_state(body)`, `read_observation(body)`, `locate_pixels(body, image, pixels)`,
    `read_camera_geometry(body, image)`, `read_action(body, arm)`, `hold(body, arm)`, `release(body, arm)`,
    `await send_action(body, actions)`, `pick_image(path)` and `log(message)`.

    Write parameterized programs (body, arm, target pixel/direction, heights) for one contact-bounded segment
    with explicit post-action checks; stop early and return `ProgramResult(ok=False, reason=..., metrics=...)`
    whenever a check fails instead of pushing onward.

    Args:
        name: Lowercase program name (letters, digits, underscores, starting with a letter), e.g. `grasp_bottle`.
        source: Full Python module source defining `async def run(robot, ...)`.
        summary: One-line summary of what this version does or what changed from the previous version.
    """
    try:
        meta, check, path = save_program(ctx.deps.session_dir, name, source, summary)
    except ValueError as e:
        raise ToolError(str(e)) from None
    return {
        "name": meta.name,
        "version": meta.version,
        "path": relative_path(ctx.deps.session_dir, path),
        "summary": meta.summary,
        "params": [param.model_dump() for param in meta.params],
        "warnings": check.warnings,
        "next_step": f"call dry_run_program(name={name!r}, version={meta.version}, body=..., arm=..., params=...)",
    }


@tool
async def dry_run_program(
    ctx: TurnContext[CodingAgentDeps],
    name: str,
    body: str,
    arm: str,
    version: int | None = None,
    params: dict[str, Any] | None = None,
    preview_image: str | None = None,
) -> ToolResult:
    """Dry-run a saved program version on the robot's current snapshot without moving the real robot.

    Reads (`read_state`, `read_observation`, `locate_pixels`, `read_camera_geometry`) run against the live
    snapshot; actions (`send_action`, `hold`, `release`) are validated against `body.json`, kinematically
    simulated on a local arm state copy, checked against measured depth points on gripper close, and never
    written to `action.json`. Also renders a preview PNG projecting the planned trajectory and 3D gripper
    ghost onto the camera image(s), returned to you so you can inspect it before delivery.

    Args:
        name: The saved program's name.
        body: The body to dry-run against, as `list_bodies` names it.
        arm: The arm the program drives, one of `body`'s arms.
        version: Version number to dry-run; leave out for the latest version.
        params: Keyword parameters to pass to `run(robot, **params)` (body and arm are filled automatically if
            declared and omitted).
        preview_image: Optional snapshot camera image path to draw the preview on; leave out to render the
            arm's wrist camera and overview camera from the latest snapshot.
    """
    deps = ctx.deps
    try:
        report = await run_dry_run(
            deps.session_dir,
            name,
            version,
            body=body,
            arm=arm,
            params=params,
        )
    except (FileNotFoundError, ValueError, Exception) as e:  # report dry-run setup failures cleanly to the agent
        raise ToolError(f"dry run failed to start: {e}") from None

    images: list[str] = []
    preview = render_dry_run_preview(deps.session_dir, report, preview_image=preview_image)
    if preview is not None:
        deps.dry_run_counter += 1
        preview_path = (
            deps.node.artifacts_dir
            / "dry_runs"
            / f"{report.program}-v{report.version}-{deps.dry_run_counter}.png"
        )
        preview_path.parent.mkdir(parents=True, exist_ok=True)
        preview.save(preview_path)
        shown = relative_path(deps.session_dir, preview_path)
        report = report.model_copy(update={"preview_image": shown})
        images.append(shown)

    record_dry_run(deps.session_dir, report)
    return ToolResult(content=json.dumps(rounded(report.model_dump()), ensure_ascii=False), images=images)


@tool
async def deliver_program(
    ctx: TurnContext[CodingAgentDeps],
    name: str,
    version: int,
    summary: str,
    params_example: dict[str, Any] | None = None,
    notes: str = "",
) -> str:
    """Deliver a dry-run-verified program version and its preview image back to the requesting node.

    Refused unless `dry_run_program` has already run and passed (`ok=True`) on this exact `(name, version)`:
    fix any issue and dry-run again before delivering. Once delivered, your turn for this request ends cleanly.

    Args:
        name: The program's name.
        version: The version number to deliver.
        summary: Short description of what the program does and what checks it performs.
        params_example: Example JSON `params` dict for `run_program`, matching the tested dry-run parameters.
        notes: Optional caveats or conditions the operating node should inspect in the preview before calling.
    """
    deps = ctx.deps
    if deps.active_sender is None or deps.active_seq is None:
        raise ToolError("there is no active request to deliver a program to")
    try:
        meta, _, path = read_program_record(deps.session_dir, name, version)
    except (FileNotFoundError, ValueError) as e:
        raise ToolError(str(e)) from None
    if meta.dry_run is None:
        raise ToolError(
            f"program {name} v{version} has not been dry-run yet; call dry_run_program first"
        )
    if not meta.dry_run.ok:
        raise ToolError(
            f"program {name} v{version} failed its last dry run ({meta.dry_run.reason}); "
            "fix the program, write a new version, and pass dry_run_program before delivering"
        )

    refs: list[Ref] = []
    if meta.dry_run.preview_image is not None:
        src = deps.session_dir / meta.dry_run.preview_image
        if src.is_file():
            ref = Ref(
                producer=deps.node.node_id,
                producer_instance=deps.node.instance_id,
                folder="programs",
                key=f"{deps.active_seq}-{name}-v{version}",
            )
            target_dir = deps.node.ref_dir(ref)
            target_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, target_dir / "preview.png")
            refs.append(ref)

    example = params_example if params_example is not None else meta.dry_run.params
    planned = [
        f"{a.step}. {a.arm} {a.action_type}({json.dumps(a.parameters, ensure_ascii=False)})"
        + (f" [{a.move_distance_cm:.1f} cm]" if a.move_distance_cm else "")
        for a in meta.dry_run.planned_actions
    ]
    lines = [
        f"Delivered program {name!r} v{version} ({relative_path(deps.session_dir, path)}).",
        f"Summary: {summary}",
        f"Dry run: passed ({len(meta.dry_run.planned_actions)} planned step(s) on {meta.dry_run.body}.{meta.dry_run.arm}).",
        "Planned steps:\n" + ("\n".join(planned) if planned else "(none)"),
        f"Call with: run_program(program={name!r}, version={version}, params={json.dumps(example, ensure_ascii=False)})",
    ]
    if meta.dry_run.warnings:
        lines.append("Dry-run warnings: " + "; ".join(meta.dry_run.warnings))
    if notes.strip():
        lines.append(f"Notes: {notes.strip()}")

    payload = {
        "program": name,
        "version": version,
        "path": relative_path(deps.session_dir, path),
        "summary": summary,
        "params": [param.model_dump() for param in meta.params],
        "params_example": example,
        "dry_run_ok": True,
        "planned_steps": len(meta.dry_run.planned_actions),
        "warnings": meta.dry_run.warnings,
    }
    try:
        await deps.node.send_message(deps.active_sender, text="\n".join(lines), data=payload, refs=refs)
    except NodeError as e:
        raise ToolError(f"could not deliver to {deps.active_sender!r}: {e}") from None
    deps.delivered = True
    deps.delivered_count += 1
    return f"delivered {name!r} v{version} to {deps.active_sender}"


TOOLS: list[Tool] = [list_programs, read_program, write_program, dry_run_program, deliver_program]
