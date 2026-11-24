"""The conversation's robot, through the robot layer's client: its bodies, what each one shows, and acting on them.

Every tool names the body it is about and is one call of that body's `RobotClient`, made afresh each time; the
client reads and writes the body's files. The paths handed out, each camera's image and depth file, are relative
to the conversation's folder like any library tool's: an image for the tools that take one. The one path a tool
here takes is the image `locate_pixels` locates pixels on, which ties them to the depth and camera matrices of
that same snapshot; it marks them on that image with `image_process`, so the agent sees where they are. An agent
never deals in ticks: an action says what to do, the simulation works out for how long, and the snapshots come
without their tick.

Reading needs only the conversation's folder. Holding, releasing and sending act on the robot as the agent
calling them: in the run it acts in, as the node it is. The robot records both, so an arm one agent holds, no
other can take. Sending moves the robot, so it `needs_approval`: an agent that asks before such calls waits for
the user first.
"""

from __future__ import annotations

import json
from typing import Annotated, Any

from pydantic import Field
from robot import RobotClient, body_names

from emerge.agent.state import TurnContext
from emerge.agent.tool import Tool, ToolResult, tool
from emerge.tools_library import LibraryDeps
from emerge.tools_library.files import relative_path, resolve_path
from emerge.tools_library.images import Annotation, Panel, image_process

# Half the side, in pixels of the camera image, of the square locate_pixels marks a pixel with.
MARK = 8


@tool
def list_bodies(ctx: TurnContext[LibraryDeps]) -> dict[str, Any] | str:
    """The bodies of this conversation's robot, by name, with what each one is: where its base stands in the
    world ([x, y, z, qw, qx, qy, qz], metres), and its own arms, cameras and action types, each with what it
    is; for an action type, its parameters and what it does.

    Every other robot tool names one of these bodies.
    """
    bodies = {name: _robot_client(ctx, name).read_body() for name in body_names(ctx.deps.session_dir)}
    return bodies or "This conversation has no robot bodies: it has no simulation, or its simulation has not started yet."


@tool
def read_state(ctx: TurnContext[LibraryDeps], body: str) -> dict[str, Any] | str:
    """A body's arms at its latest snapshot: each arm's joint angles (rad), its end effector's pose [x, y, z, qw,
    qx, qy, qz] in the body's own frame (metres), and its gripper opening, from 0 (closed) to 1 (fully open).

    Args:
        body: The body, as list_bodies names it.
    """
    state = _robot_client(ctx, body).read_state()
    if state is None:
        return f"body {body!r} has no snapshot yet"
    del state["tick"]
    return state


@tool
def read_observation(ctx: TurnContext[LibraryDeps], body: str) -> ToolResult | str:
    """What a body's cameras see at its latest snapshot: one image per camera, in the order the cameras are
    listed, with each camera's image file (its path relative to this conversation's folder, for the tools that
    take an image), its depth file, 3x3 intrinsics and 4x4 camera-to-body extrinsics, and the snapshot's extra
    fields (the task instruction, for one).

    A camera that measures depth has a depth file (.npz, metres), null for one that does not: you see only the
    images, and locate_pixels turns pixels of an image into points with the depth taken with it. A camera's
    frame is OpenCV's: x to the right of the image, y down it, z along the line of sight.

    Args:
        body: The body, as list_bodies names it.
    """
    observation = _robot_client(ctx, body).read_observation()
    if observation is None:
        return f"body {body!r} has no snapshot yet"
    del observation["tick"]
    for camera in observation["cameras"].values():
        camera["image"] = relative_path(ctx.deps.session_dir, camera["image"])
        if camera["depth"] is not None:
            camera["depth"] = relative_path(ctx.deps.session_dir, camera["depth"])
    images = [camera["image"] for camera in observation["cameras"].values()]
    return ToolResult(content=json.dumps(observation, ensure_ascii=False), images=images)


@tool
def locate_pixels(
    ctx: TurnContext[LibraryDeps],
    body: str,
    image: str,
    pixels: Annotated[list[Annotated[list[float], Field(min_length=2, max_length=2)]], Field(min_length=1)],
) -> ToolResult:
    """Where pixels of a camera image lie in a body's frame, by the depth the camera took with that image: for
    each pixel, the point [x, y, z] (metres) on what it shows, in the frame of the body's end-effector poses. So
    a pixel on the spot of an object to grasp gives the point to send the end effector to, the grasp point
    between its fingers.

    Pick the pixels on an image read_observation showed you and give that image: the points are where things
    were when it was taken, even if the world has moved since. Each comes back with its depth, the nearest and
    farthest depth within 3 pixels, and the image with each pixel marked by a numbered square centred on it.
    Look at the marks before using the points: a mark off the spot you meant gives a point elsewhere. Where the
    nearest and farthest depth differ by more than about 2 cm the pixel lies on an edge: its point may be on what
    is behind the object or in front of it, such as a gripper; pick a pixel further inside. A point is null where
    the camera measured nothing.

    Args:
        body: The body, as list_bodies names it.
        image: The camera image the pixels were picked on, its path as read_observation gave it; its camera must
            measure depth (have a depth file).
        pixels: [[u, v], ...]: u the column from the left, v the row from the top of that image, in its own
            pixels, fractions allowed.
    """
    located = _robot_client(ctx, body).locate_pixels(resolve_path(ctx.deps.session_dir, image), pixels)
    marks = [
        Annotation(kind="box", points=[[u - MARK, v - MARK], [u + MARK, v + MARK]], text=str(number), color="magenta")
        for number, (u, v) in enumerate(pixels)
    ]
    marked = image_process.fn(ctx, [Panel(image=image, annotations=marks, label=located["camera"])])
    located["marked_image"] = json.loads(marked.content)["image"]
    return ToolResult(content=json.dumps(located, ensure_ascii=False), images=marked.images)


@tool
def read_action(ctx: TurnContext[LibraryDeps], body: str, arm: str) -> dict[str, Any] | str:
    """An arm's current action, or the last one it did: its id, type and parameters, its status (pending,
    running, completed or failed) and, once it has ended, its result.

    Read it again until it has ended. Once it has, read_state and read_observation show the world after it. An
    action goes on for as long as its move needs, and one that has run its course before the others that
    started with it (yours or other agents') stays running, its arm holding still, until they have too.
    Completed means the action has run, not that the arm got where it was sent or the gripper caught
    something: look at the state and images to know.

    Args:
        body: The body the arm belongs to.
        arm: The arm.
    """
    return _robot_client(ctx, body).read_action(arm) or f"{arm} has had no action yet."


@tool
def hold(ctx: TurnContext[LibraryDeps], body: str, arm: str) -> str:
    """Hold an arm for the current run. While an arm is held and has no action, the whole simulation stands
    still, every body included, until the arm is given one: hold the arms you drive step by step, so the
    world waits for your next step.

    Release every arm you hold as soon as you will send it nothing more; an arm left held stops the robot.

    Args:
        body: The body the arm belongs to.
        arm: The arm to hold.
    """
    _robot_client(ctx, body, acting=True).hold(arm)
    return f"holding {arm} of body {body!r}"


@tool
def release(ctx: TurnContext[LibraryDeps], body: str, arm: str) -> str:
    """Release an arm held for the current run: the simulation stops waiting for it.

    Args:
        body: The body the arm belongs to.
        arm: The arm to release.
    """
    _robot_client(ctx, body, acting=True).release(arm)
    return f"released {arm} of body {body!r}"


def _send_action_approval_text(ctx: TurnContext[LibraryDeps], arguments: dict[str, Any]) -> str:
    """A send_action call as the user approving it reads it: the body, and each arm's action with its parameters."""
    lines = [f"body {arguments['body']}:"]
    for arm, action in arguments["actions"].items():
        parameters = json.dumps(action.get("parameters", {}), ensure_ascii=False)
        lines.append(f"  {arm}: {action.get('action_type')} {parameters}")
    return "\n".join(lines)


@tool(needs_approval=_send_action_approval_text)
def send_action(ctx: TurnContext[LibraryDeps], body: str, actions: dict[str, dict[str, Any]]) -> dict[str, str]:
    """Send actions to arms of one body, in the current run; returns each arm's action id. Actions sent
    together start at the same moment, once the simulation starts its next execution. An action says where an
    arm or gripper is to go, not how long to take: a larger move takes longer.

    Nothing is sent when an arm or an action type is not the body's, an arm is held by another node of the
    run, or an arm still has an unfinished action of the run. Actions cannot be taken back: know the scene
    before acting. read_action tells how each one goes. A send may first wait for the user's approval; a
    declined send sends nothing.

    Args:
        body: The body the arms belong to.
        actions: Each arm's action, {arm: {"action_type": ..., "parameters": {...}}}, with an action type and
            its parameters as list_bodies gives them for the body.
    """
    return _robot_client(ctx, body, acting=True).send_action(actions)


TOOLS: list[Tool] = [
    list_bodies, read_state, read_observation, locate_pixels, read_action, hold, release, send_action,
]


def _robot_client(ctx: TurnContext[LibraryDeps], body: str, *, acting: bool = False) -> RobotClient:
    """The body's client; one that acts does so as the calling agent, in the run it acts in."""
    deps = ctx.deps
    if acting:
        return RobotClient(deps.session_dir, body, run=deps.run_id, node=deps.node_id)
    return RobotClient(deps.session_dir, body)
