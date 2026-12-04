"""The conversation's robot, through the robot layer's client: its bodies, what each one shows, and acting on them.

Every tool names the body it is about and is made of calls of that body's `RobotClient`, made afresh each time;
the client reads and writes the body's files. The paths handed out, each camera's image and depth file, are
relative to the conversation's folder like any library tool's: an image for the tools that take one. An
observation comes without its cameras' matrices, which would be most of its text: an agent's history sends each
observation again with every later request, and the agent seldom reads them. The one path a tool here takes is
a camera image, which ties it to its snapshot (`RobotClient.read_camera`): `locate_pixels` turns pixels of it
into points with the depth and matrices of that snapshot, tells where each lies from the body's grippers as they
are now, and marks them on the image with `image_process`, so the agent sees where they are;
`read_camera_geometry` hands those matrices to an agent that needs them in numbers.
An agent never deals in ticks: an action says what to do, the simulation works out for how long, and the
snapshots come without their tick.

Reading needs only the conversation's folder. Holding, releasing and sending act on the robot as the agent
calling them: in the run it acts in, as the node it is. The robot records both, so an arm one agent holds, no
other can take. Sending moves the robot, so it `needs_approval`: an agent that asks before such calls waits for
the user first.

`send_action` is the one tool that waits: having sent, it watches the actions until they end and hands back how
they ended with the body's state and observation after them, the same as `read_state` and `read_observation`
give, so an agent acts and sees what came of it in one call, as a computer-use agent's action comes back with
its screenshot. The client itself never waits; the waiting is the tool's, awaited, so a stopped agent stops it.

Once compaction clears an old result (agent/context.py), two of the tools keep something of it (`old_result`):
`send_action` how its actions ended and where each arm's end effector and gripper were after them, `locate_pixels`
its points. Of the others, and of every image, only a note naming the call and the images' paths stays.
"""

from __future__ import annotations

import asyncio
import json
from typing import Annotated, Any

import numpy as np
from PIL import Image
from pydantic import Field
from robot import RobotClient, body_names
from robot.base.protocol.actions import UNFINISHED
from robot.base.protocol.frames import pose_matrix

from emerge.agent.state import TurnContext
from emerge.agent.tool import Tool, ToolResult, tool
from emerge.tools_library import LibraryDeps, rounded
from emerge.tools_library.files import relative_path, resolve_path
from emerge.tools_library.images import Annotation, Panel, image_process

# Half the side, in pixels of the camera image, of the square locate_pixels marks a pixel with.
MARK = 8

# Seconds between two looks at whether the actions send_action waits for have ended.
ACTION_POLL = 0.1


# Included with the review image so that the reader and offline replay use the same evidence standard.
RELEASE_REVIEW = (
    "First establish acquisition from target motion coupled to the fingers. Then follow their relative "
    "motion until the intended handoff, stable support, or completion of the tool stroke. Report LOST if the "
    "object was acquired and leaves the fingers while unsupported, falls, tumbles, or stops following them "
    "before that point. Report HELD only with visible sustained control into the intended handoff or use. "
    "Finding an object near the goal or a brief lift alone is insufficient. EMPTY requires observing the "
    "target stay behind throughout the pickup. If occlusion or unsampled time prevents distinguishing a "
    "drop from a deliberate release, report UNKNOWN. Cite the frames supporting acquisition and separation "
    "or continued control."
)


@tool
def list_bodies(ctx: TurnContext[LibraryDeps]) -> dict[str, Any] | str:
    """The bodies of this conversation's robot, by name, with what each one is: where its base stands in the
    world ([x, y, z, qw, qx, qy, qz], metres), and its own arms, cameras and action types, each with what it
    is; for an action type, its parameters and what it does.

    Every other robot tool names one of these bodies.
    """
    # The grippers' meshes are for programs that draw a gripper or check what it would run into, not for reading.
    bodies = {
        name: {key: value for key, value in _robot_client(ctx, name).read_body().items() if key != "grippers"}
        for name in body_names(ctx.deps.session_dir)
    }
    if not bodies:
        return "This conversation has no robot bodies: it has no simulation, or its simulation has not started yet."
    return rounded(bodies)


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
    return rounded(state)


@tool
def read_observation(ctx: TurnContext[LibraryDeps], body: str) -> ToolResult | str:
    """What a body's cameras see at its latest snapshot: one image per camera, in the order the cameras are
    listed, with each camera's image file (its path relative to this conversation's folder, for the tools that
    take an image) and depth file, and the snapshot's extra fields (the task instruction, for one).

    A camera that measures depth has a depth file (.npz, metres), null for one that does not: you see only the
    images, and locate_pixels turns pixels of an image into points with the depth taken with it. When you need
    a camera's intrinsics and extrinsics, read_camera_geometry gives them for one of its images.

    Args:
        body: The body, as list_bodies names it.
    """
    observation = _observation(ctx, _robot_client(ctx, body))
    if observation is None:
        return f"body {body!r} has no snapshot yet"
    return ToolResult(content=json.dumps(observation, ensure_ascii=False), images=_images(observation))


@tool
def compare_action(
    ctx: TurnContext[LibraryDeps], body: str, images: list[str], arm: str | None = None,
    target_pixels: list[list[float]] | None = None, check_release: bool = False,
) -> ToolResult:
    """Compare camera observations across one action. Returns a chronological image strip and measured motion.

    For a lift, inspect whether the same target left its support with the fingers. An empty lift, a slip after
    pickup and an intentional release are different outcomes. If contact or motion is obscured, report unknown.
    A partially open gripper after lifting is only aperture evidence. It cannot identify an object.

    Args:
        body: Body whose archived snapshots supplied the images.
        images: Original same-camera images in time order, including the approach and the end of the action.
        arm: Optional arm for measured xyz displacement in body coordinates (metres) and opening (0 to 1).
        target_pixels: Optional [before, after] pixel coordinates of the same visible rigid object feature.
            Requires registered depth in both frames. Use an upright body frame to interpret a vertical lift.
        check_release: For suspected slips, supply up to 25 ordered views spanning pickup through release.
            Adds the evidence criteria for distinguishing a premature drop from a planned handoff.
    """
    root = ctx.deps.session_dir
    paths = [resolve_path(root, image) for image in images]
    result = _robot_client(ctx, body).compare_action(paths, arm, target_pixels, check_release=check_release)
    panels = []
    for i, (image, path) in enumerate(zip(images, paths, strict=True)):
        scale = 1.0
        if check_release and len(images) > 12:
            with Image.open(path) as source:
                scale = min(1.0, 384 / max(source.size))
        panels.append(Panel(image=image, scale=scale, label=f"{i+1}/{len(images)}"))
    columns = 5 if check_release and len(images) > 12 else min(len(panels), 3)
    marked = image_process.fn(ctx, panels, columns=columns)
    if check_release:
        result["release_review"] = RELEASE_REVIEW
    result["comparison_image"] = json.loads(marked.content)["image"]
    return ToolResult(content=json.dumps(result), images=marked.images)


def _located_old_result(arguments: dict[str, Any], text: str) -> str:
    """What stays of a locate_pixels result once compaction clears it: each point, where it is in the body's frame
    and from its grippers."""
    located = json.loads(text)
    points = [{key: point[key] for key in ("pixel", "point", "from_gripper")} for point in located["points"]]
    return json.dumps({"camera": located["camera"], "points": points}, ensure_ascii=False)


@tool(old_result=_located_old_result)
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
    farthest depth within 3 pixels, and the image with each pixel marked by a numbered square centred on it. Each
    point also says, in `from_gripper`, where it lies from each of the body's grippers as they are now, by arm, in
    the gripper's own directions, centimetres: forward (where its fingers point), left, and up (its wrist camera's
    side), the directions the ego actions move along.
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
    robot = _robot_client(ctx, body)
    located = robot.locate_pixels(resolve_path(ctx.deps.session_dir, image), pixels)
    # Each gripper's pose now, inverted: it takes a point in the body's frame to the gripper's own.
    arms = robot.read_state()["arms"]
    to_grippers = {arm: np.linalg.inv(pose_matrix(state["ee_pose"])) for arm, state in arms.items()}
    for entry in located["points"]:
        point = entry["point"]
        entry["from_gripper"] = None if point is None else {
            arm: dict(zip(("forward", "left", "up"), (100 * (to_gripper @ [*point, 1.0])[:3]).tolist()))
            for arm, to_gripper in to_grippers.items()
        }
    marks = [
        Annotation(kind="box", points=[[u - MARK, v - MARK], [u + MARK, v + MARK]], text=str(number), color="magenta")
        for number, (u, v) in enumerate(pixels)
    ]
    marked = image_process.fn(ctx, [Panel(image=image, annotations=marks, label=located["camera"])])
    located["marked_image"] = json.loads(marked.content)["image"]
    return ToolResult(content=json.dumps(rounded(located), ensure_ascii=False), images=marked.images)


@tool
def read_camera_geometry(ctx: TurnContext[LibraryDeps], body: str, image: str) -> dict[str, Any]:
    """The geometry of the camera that took a camera image, as it was when it took it: the camera's name, its
    3x3 intrinsics [[fx, 0, cx], [0, fy, cy], [0, 0, 1]] (pixels; pixel [u, v] is column u from the left, row v
    from the top) and its 4x4 extrinsics, which take a point [x, y, z, 1] of the camera's frame to the body's
    own frame, that of its end-effector poses and of the points locate_pixels gives (metres). The camera's frame
    is OpenCV's: x to the right of the image, y down it, z along the line of sight; the depth locate_pixels
    gives for a pixel is its z in this frame. A wrist camera moves with its arm: its extrinsics are those of
    when the image was taken.

    To find where something you see is, to grasp it say, give its pixels to locate_pixels, which works these
    out itself. This is for what needs the numbers themselves: where a camera stands and which way it looks,
    choosing a view, projecting a point into an image, and other computations with the calibration.

    Args:
        body: The body whose camera took the image, as list_bodies names it.
        image: The camera image, its path as read_observation gave it.
    """
    entry = _robot_client(ctx, body).read_camera(resolve_path(ctx.deps.session_dir, image))
    return rounded({key: entry[key] for key in ("camera", "intrinsics", "extrinsics")})


@tool
def read_action(ctx: TurnContext[LibraryDeps], body: str, arm: str) -> dict[str, Any] | str:
    """An arm's current action, or the last one it did: its id, type and parameters, its status (pending,
    running, completed or failed) and, once it has ended, its result.

    send_action waits for the actions it sends and tells how they ended: this is for an action sent by another
    agent, or one of yours that send_action left before it started. An action goes on for as long as its move
    needs, and one that has run its course before the others that started with it stays running, its arm
    holding still, until they have too. Completed means the action has run, not that the arm got where it was
    sent or the gripper caught something.

    Args:
        body: The body the arm belongs to.
        arm: The arm.
    """
    return rounded(_robot_client(ctx, body).read_action(arm)) or f"{arm} has had no action yet."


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


def _send_action_old_result(arguments: dict[str, Any], text: str) -> str:
    """What stays of a send_action result once compaction clears it: how each action ended, and where each arm's
    end effector and gripper were after them."""
    sent = json.loads(text)
    arms = {arm: {key: state[key] for key in ("ee_pose", "gripper")} for arm, state in sent["arms"].items()}
    return json.dumps({"actions": sent["actions"], "arms": arms}, ensure_ascii=False)


@tool(needs_approval=_send_action_approval_text, old_result=_send_action_old_result)
async def send_action(
    ctx: TurnContext[LibraryDeps], body: str, actions: dict[str, dict[str, Any]]
) -> ToolResult | str:
    """Send actions to arms of one body, in the current run, and wait for them to end. Returns how each one
    ended, its status (completed or failed) and the simulation's sentence on it, with the body's state and what
    its cameras see after them, as read_state and read_observation give them, the images included. Actions sent
    together start at the same moment, once the simulation starts its next execution, and end together. An
    action says where an arm or gripper is to go, not how long to take: a larger move takes longer.

    Completed means the action has run, not that the arm got where it was sent or the gripper caught
    something: the state and images show what happened. The simulation starts an execution once every held arm
    has an action, so the wait takes in other agents still deciding. While an arm you hold, of this body or
    another, has no action, it would be waiting for you: the send then returns at once, its actions not
    started, and they start once that arm has its action (a send to its body, which waits for them all) or is
    released.

    Nothing is sent when an arm or an action type is not the body's, an arm is held by another node of the
    run, or an arm still has an unfinished action of the run. Actions cannot be taken back: know the scene
    before acting. A send may first wait for the user's approval; a declined send sends nothing.

    Args:
        body: The body the arms belong to.
        actions: Each arm's action, {arm: {"action_type": ..., "parameters": {...}}}, with an action type and
            its parameters as list_bodies gives them for the body.
    """
    robot = _robot_client(ctx, body, acting=True)
    sent = robot.send_action(actions)
    idle = [f"{arm} of body {name!r}" for name in body_names(ctx.deps.session_dir)
            for arm in _robot_client(ctx, name, acting=True).held_without_action()]
    if idle:
        return (f"sent, not started: you hold {', '.join(idle)} with no action, and the simulation starts these "
                f"actions once every held arm has one")
    while any(robot.read_action(arm)["status"] in UNFINISHED for arm in sent):
        await asyncio.sleep(ACTION_POLL)
    ended = {arm: {key: robot.read_action(arm)[key] for key in ("status", "result")} for arm in sent}
    # The state and the images of one tick: a later execution may have begun since, if no arm waits for this node.
    state = robot.read_state()
    observation = _observation(ctx, robot, state.pop("tick"))
    return ToolResult(content=json.dumps({"actions": ended, **rounded(state), **observation}, ensure_ascii=False),
                      images=_images(observation))


TOOLS: list[Tool] = [
    list_bodies, read_state, read_observation, compare_action, locate_pixels, read_camera_geometry, read_action, hold, release,
    send_action,
]


def _robot_client(ctx: TurnContext[LibraryDeps], body: str, *, acting: bool = False) -> RobotClient:
    """The body's client; one that acts does so as the calling agent, in the run it acts in."""
    deps = ctx.deps
    if acting:
        return RobotClient(deps.session_dir, body, run=deps.run_id, node=deps.node_id)
    return RobotClient(deps.session_dir, body)


def _observation(
    ctx: TurnContext[LibraryDeps], robot: RobotClient, tick: int | None = None
) -> dict[str, Any] | None:
    """The body's observation as the tools give it, the latest or that of `tick`: each camera's image and depth
    file, relative to the conversation's folder, and the extra fields; neither its tick nor its cameras'
    matrices. None when there is no such observation."""
    observation = robot.read_observation(tick)
    if observation is None:
        return None
    root = ctx.deps.session_dir
    cameras = {
        name: {
            "image": relative_path(root, camera["image"]),
            "depth": relative_path(root, camera["depth"]) if camera["depth"] is not None else None,
        }
        for name, camera in observation["cameras"].items()
    }
    return {"cameras": cameras, "extra": observation["extra"]}


def _images(observation: dict[str, Any]) -> list[str]:
    """The observation's camera images, in the order of its cameras: what the model is shown of it."""
    return [camera["image"] for camera in observation["cameras"].values()]
