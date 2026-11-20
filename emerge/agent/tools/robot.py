"""The conversation's robot, through the robot layer's client: its bodies, what each one shows, and acting on them.

Every tool names the body it is about and is one call of that body's `RobotClient`, made afresh each time; the
client reads and writes the body's files, so nothing here hands out or takes a path. Reading needs no run.
Holding, releasing and sending act on the robot as the main agent in the current run, so they need one. Sending
moves the robot: in the `ask` permission mode every send waits for the user's approval (agent/permissions.py).
"""

from __future__ import annotations

import json
from typing import Any

from robot import RobotClient, body_names

from emerge.agent.state import RunContext
from emerge.agent.tool import Tool, ToolResult, tool
from emerge.agent.tools import ToolContext

# The node the main agent acts as: what action.json records as the holder of an arm it holds.
NODE = "main_agent"


@tool
def list_bodies(ctx: RunContext[ToolContext]) -> dict[str, Any] | str:
    """The bodies of this conversation's robot, by name, with what each one is: where its base stands in the
    world ([x, y, z, qw, qx, qy, qz], metres), and its own arms, cameras and action types, each with what it
    is; for an action type, its parameters and what it does.

    Every other robot tool names one of these bodies.
    """
    bodies = {name: _client(ctx, name).read_body() for name in body_names(ctx.deps.session_dir)}
    return bodies or "This conversation has no robot bodies: it has no simulation, or its simulation has not started yet."


@tool
def read_state(ctx: RunContext[ToolContext], body: str, tick: int | None = None) -> dict[str, Any] | str:
    """A body's arms at its latest snapshot, or at tick `tick`: each arm's joint angles (rad), its end
    effector's pose [x, y, z, qw, qx, qy, qz] in the body's own frame (metres), and its gripper opening, from
    0 (closed) to 1 (fully open).

    The snapshot's tick comes with it: give it as `step` to the actions decided on it.

    Args:
        body: The body, as list_bodies names it.
        tick: A past snapshot's tick; leave out for the latest.
    """
    return _client(ctx, body).read_state(tick) or f"body {body!r} has no snapshot {'yet' if tick is None else f'of tick {tick}'}"


@tool
def read_observation(ctx: RunContext[ToolContext], body: str, tick: int | None = None) -> ToolResult | str:
    """What a body's cameras see at its latest snapshot, or at tick `tick`: one image per camera, in the order
    the cameras are listed, with each camera's 3x3 intrinsics and 4x4 camera-to-body extrinsics, and the
    snapshot's extra fields (the task instruction, for one).

    The snapshot's tick comes with it: give it as `step` to the actions decided on it.

    Args:
        body: The body, as list_bodies names it.
        tick: A past snapshot's tick; leave out for the latest.
    """
    observation = _client(ctx, body).read_observation(tick)
    if observation is None:
        return f"body {body!r} has no snapshot {'yet' if tick is None else f'of tick {tick}'}"
    images = [camera.pop("image") for camera in observation["cameras"].values()]
    return ToolResult(content=json.dumps(observation, ensure_ascii=False), images=images)


@tool
def read_action(ctx: RunContext[ToolContext], body: str, arm: str) -> dict[str, Any] | str:
    """An arm's current action, or the last one it did: its id, type and parameters, the tick it was decided
    on (`step`), its status (pending, running, completed or failed) and, once it has ended, its result.

    Read it again until it has ended. Once it has, read_state and read_observation show the world after it,
    unless arms that started with it are still moving: then the next snapshot, of a later tick, comes when
    they stop.

    Args:
        body: The body the arm belongs to.
        arm: The arm.
    """
    return _client(ctx, body).read_action(arm) or f"{arm} has had no action yet."


@tool
def hold(ctx: RunContext[ToolContext], body: str, arm: str) -> str:
    """Hold an arm for the current run. While an arm is held and has no action, the whole simulation stands
    still, every body included, until the arm is given one: hold the arms you drive step by step, so the
    world waits for your next step.

    Release every arm you hold as soon as you will send it nothing more; an arm left held stops the robot.

    Args:
        body: The body the arm belongs to.
        arm: The arm to hold.
    """
    _client(ctx, body, acting=True).hold(arm)
    return f"holding {arm} of body {body!r}"


@tool
def release(ctx: RunContext[ToolContext], body: str, arm: str) -> str:
    """Release an arm held for the current run: the simulation stops waiting for it.

    Args:
        body: The body the arm belongs to.
        arm: The arm to release.
    """
    _client(ctx, body, acting=True).release(arm)
    return f"released {arm} of body {body!r}"


def _describe_send(ctx: RunContext[ToolContext], arguments: dict[str, Any]) -> str:
    """A send_action call as the user approving it reads it: the body, and each arm's action with its parameters."""
    lines = [f"body {arguments['body']}, decided on the snapshot of tick {arguments['step']}:"]
    for arm, action in arguments["actions"].items():
        parameters = json.dumps(action.get("parameters", {}), ensure_ascii=False)
        lines.append(f"  {arm}: {action.get('action_type')} {parameters}")
    return "\n".join(lines)


@tool(needs_approval=_describe_send)
def send_action(ctx: RunContext[ToolContext], body: str, actions: dict[str, dict[str, Any]], step: int) -> dict[str, str]:
    """Send actions to arms of one body, in the current run; returns each arm's action id. Actions sent
    together start on the same tick, once the simulation starts its next execution.

    Nothing is sent when an arm or an action type is not the body's, an arm is held by another node of the
    run, or an arm still has an unfinished action of the run. Actions cannot be taken back: know the scene
    before acting. read_action tells how each one goes. A send may first wait for the user's approval; a
    declined send sends nothing.

    Args:
        body: The body the arms belong to.
        actions: Each arm's action, {arm: {"action_type": ..., "parameters": {...}}}, with an action type and
            its parameters as list_bodies gives them for the body.
        step: The tick of the snapshot the actions were decided on, as read_state or read_observation gave it.
    """
    return _client(ctx, body, acting=True).send_action(actions, step)


TOOLS: list[Tool] = [list_bodies, read_state, read_observation, read_action, hold, release, send_action]


def _client(ctx: RunContext[ToolContext], body: str, *, acting: bool = False) -> RobotClient:
    """The body's client, as the main agent; acting on the robot needs the current run, reading does not."""
    deps = ctx.deps
    return RobotClient(deps.session_dir, body, run=deps.run_id() if acting else deps.session.current_run_id, node=NODE)
