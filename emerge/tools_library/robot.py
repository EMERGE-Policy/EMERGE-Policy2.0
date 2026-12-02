"""The conversation's robot, through the robot layer's client: its bodies, what each one shows, and acting on them.

Every tool names the body it is about and is one call of that body's `RobotClient`, made afresh each time; the
client reads and writes the body's files. The paths handed out, each camera's image and depth file, are relative
to the conversation's folder like any library tool's: an image for the tools that take one. The snapshot images
`read_observation` gives also tie `locate_pixels` and `preview_grasp` to the depth and camera matrices of
that same snapshot; both mark or draw on that image via `images.py`, so the agent sees where points or
target poses lie. An agent never deals in ticks: an action says what to do, the simulation works out for
how long, and the snapshots come without their tick.

Reading needs only the conversation's folder. Holding, releasing and sending act on the robot as the agent
calling them: in the run it acts in, as the node it is. The robot records both, so an arm one agent holds, no
other can take. Sending moves the robot, so it `needs_approval`: an agent that asks before such calls waits for
the user first.
"""

from __future__ import annotations

import json
import math
from typing import Annotated, Any

import numpy as np
from PIL import Image
from pydantic import Field
from robot import RobotClient, body_names

from emerge.agent.state import TurnContext
from emerge.agent.tool import Tool, ToolResult, tool
from emerge.tools_library import LibraryDeps
from emerge.tools_library.files import relative_path, resolve_path
from emerge.tools_library.images import Annotation, Panel, image_process, render_panels

# Half the side, in pixels of the camera image, of the square locate_pixels marks a pixel with.
MARK = 8
# Colours for the end-effector axes (X: fingers forward, Y: closing direction, Z: x cross y).
_AXIS_COLORS = {"axis_x": ("red", "X"), "axis_y": ("lime", "Y"), "axis_z": ("cyan", "Z")}
# Half-span (metres) around the target depth mapped to the depth preview colour ramp.
_DEPTH_WINDOW = 0.25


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
def preview_grasp(
    ctx: TurnContext[LibraryDeps],
    body: str,
    image: str,
    pose: Annotated[list[float], Field(min_length=7, max_length=7)],
    gripper: Annotated[float, Field(ge=0.0, le=1.0)] = 1.0,
) -> ToolResult:
    """Project a target end-effector pose and gripper opening onto a camera image to preview a grasp before
    sending an action with send_action.

    Uses the snapshot's camera intrinsics, extrinsics and depth to draw the expected grasp point (G), local
    end-effector axes (X red out through the fingers, Y lime along closing, Z cyan = X x Y), and parallel
    gripper wireframe (L/R tips yellow when visible, wrist/palm white; any occluded part behind the observed
    depth surface turns orange, and G turns red when occluded, lime when clear or on_surface, yellow when
    depth is unavailable or NaN). Produces the full camera view, a zoomed crop around the target when smaller
    than the full image, and a colourised depth crop (`expected_depth ± 0.25 m`: yellow-green nearer, indigo
    farther, dark grey unmeasured/NaN) when depth is available.

    Returns the preview image path, whether the target lies inside the frame, depth clearance at G and the
    finger tips (`observed_depth - expected_depth`, metres; negative means behind the observed surface),
    keypoint status (`on_surface` within ±0.015 m, `clear`, `occluded`, `outside`, `behind_camera`, or
    `unknown`), and any occluded parts.

    Args:
        body: The body, as list_bodies names it.
        image: The camera image to project onto, its path as read_observation gave it.
        pose: Target end-effector pose [x, y, z, qw, qx, qy, qz] in the body's frame (metres).
        gripper: Target gripper opening from 0 (closed) to 1 (fully open); defaults to 1.0.
    """
    client = _robot_client(ctx, body)
    image_path = resolve_path(ctx.deps.session_dir, image)
    preview = client.preview_grasp(image_path, pose, gripper)
    shown_image = relative_path(ctx.deps.session_dir, image_path)
    with Image.open(image_path) as opened:
        source_image = opened.convert("RGB")
    width, height = source_image.size
    target = preview["target"]
    in_frame = preview["in_frame"]

    base_annotations = _grasp_annotations(preview)
    zoom_crop = _zoom_crop(preview, width, height)
    is_cropped = zoom_crop is not None and zoom_crop != [0, 0, width, height]
    full_annotations = list(base_annotations)
    if is_cropped:
        full_annotations.append(
            Annotation(kind="box", points=[zoom_crop[:2], zoom_crop[2:]], color="cyan")
        )

    camera = preview["camera"]
    clearance = target["clearance"]
    dz = f" dz={clearance:+.3f}m" if clearance is not None else ""
    panel_items: list[tuple[Image.Image, Panel, str]] = [
        (source_image, Panel(image=shown_image, annotations=full_annotations, label=f"{camera} | {target['status']}{dz}"), shown_image)
    ]
    if zoom_crop is not None:
        zoom_scale = round(min(3.0, max(1.0, height / (zoom_crop[3] - zoom_crop[1]))), 2)
        if is_cropped:
            panel_items.append(
                (
                    source_image,
                    Panel(
                        image=shown_image,
                        crop=zoom_crop,
                        scale=zoom_scale,
                        annotations=base_annotations,
                        label=f"{camera} zoom | gripper={preview['gripper']:.2f}",
                    ),
                    shown_image,
                )
            )
        if preview["depth_available"]:
            observation = client.read_observation(preview["tick"])
            assert observation is not None
            depth_file = observation["cameras"][camera]["depth"]
            assert depth_file is not None
            with np.load(depth_file) as archive:
                depth = archive["depth"]
            depth_image = _colorize_depth(depth, target["expected_depth"])
            z_exp = target["expected_depth"]
            z_label = f" z={z_exp:.3f}m" if z_exp is not None else ""
            panel_items.append(
                (
                    depth_image,
                    Panel(
                        image=shown_image,
                        crop=zoom_crop,
                        scale=zoom_scale,
                        annotations=base_annotations,
                        label=f"{camera} depth (near=yellow, far=indigo) |{z_label}",
                    ),
                    f"depth:{camera}",
                )
            )

    rendered = render_panels(ctx.deps.session_dir, ctx.deps.node_id, panel_items, columns=len(panel_items))
    preview_path = json.loads(rendered.content)["image"]
    keypoints = preview["keypoints"]
    summary = {
        "image": preview_path,
        "camera": camera,
        "pose": preview["pose"],
        "gripper": preview["gripper"],
        "in_frame": in_frame,
        "target": target,
        "fingers": {name: keypoints[name] for name in ("left_tip", "right_tip")},
        "occluded_parts": sorted(
            {seg["name"] for seg in preview["segments"] if seg["kind"] == "gripper" and seg["occluded"]}
            | {name for name, kp in keypoints.items() if not name.startswith("axis_") and kp["status"] == "occluded"}
        ),
    }
    return ToolResult(content=json.dumps(summary, ensure_ascii=False), images=rendered.images)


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
    list_bodies, read_state, read_observation, locate_pixels, preview_grasp, read_action, hold, release, send_action,
]


def _grasp_annotations(preview: dict[str, Any]) -> list[Annotation]:
    """Annotations representing the projected gripper wireframe, local axes and target point."""
    annotations: list[Annotation] = []
    for segment in preview["segments"]:
        kind = segment["kind"]
        points = [segment["start"], segment["end"]]
        if kind in _AXIS_COLORS:
            color, label = _AXIS_COLORS[kind]
            annotations.append(Annotation(kind="arrow", points=points, text=label, color=color))
        else:
            color = "orange" if segment["occluded"] else ("yellow" if "finger" in segment["name"] else "white")
            annotations.append(Annotation(kind="line", points=points, color=color))
    keypoints = preview["keypoints"]
    for name, label in (("left_tip", "L"), ("right_tip", "R")):
        pixel = keypoints[name]["pixel"]
        if pixel is not None:
            color = "orange" if keypoints[name]["status"] == "occluded" else "yellow"
            annotations.append(Annotation(kind="point", points=[pixel], text=label, color=color))
    target = preview["target"]
    if target["pixel"] is not None:
        status = target["status"]
        color = "red" if status == "occluded" else "lime" if status in ("on_surface", "clear") else "yellow"
        annotations.append(Annotation(kind="point", points=[target["pixel"]], text="G", color=color))
    return annotations


def _zoom_crop(preview: dict[str, Any], width: int, height: int) -> list[int] | None:
    """Crop box `[left, top, right, bottom]` around the projected gripper when it overlaps the image."""
    xs: list[float] = []
    ys: list[float] = []
    for segment in preview["segments"]:
        xs.extend((segment["start"][0], segment["end"][0]))
        ys.extend((segment["start"][1], segment["end"][1]))
    for keypoint in preview["keypoints"].values():
        if keypoint["pixel"] is not None:
            xs.append(keypoint["pixel"][0])
            ys.append(keypoint["pixel"][1])
    if not xs:
        return None
    x_min, x_max = min(xs), max(xs)
    y_min, y_max = min(ys), max(ys)
    if x_max < 0 or x_min > width - 1 or y_max < 0 or y_min > height - 1:
        return None
    left_bound, right_bound = max(0.0, x_min), min(float(width), x_max)
    top_bound, bottom_bound = max(0.0, y_min), min(float(height), y_max)
    cx = 0.5 * (left_bound + right_bound)
    cy = 0.5 * (top_bound + bottom_bound)
    span_w = right_bound - left_bound
    span_h = bottom_bound - top_bound
    pad = max(36.0, 0.35 * max(span_w, span_h))
    crop_w = min(width, max(160, math.ceil(span_w + 2 * pad)))
    crop_h = min(height, max(120, math.ceil(span_h + 2 * pad)))
    left = max(0, min(width - crop_w, round(cx - crop_w / 2)))
    top = max(0, min(height - crop_h, round(cy - crop_h / 2)))
    return [left, top, left + crop_w, top + crop_h]


def _colorize_depth(depth: np.ndarray, focus_depth: float | None) -> Image.Image:
    """Colour-map `depth` around `focus_depth` (near bright yellow-green, far deep indigo, NaN dark grey)."""
    valid = np.isfinite(depth)
    if focus_depth is not None and math.isfinite(focus_depth):
        center = focus_depth
    elif np.any(valid):
        center = float(np.median(depth[valid]))
    else:
        center = 1.0
    t = np.clip((depth - (center - _DEPTH_WINDOW)) / (2 * _DEPTH_WINDOW), 0.0, 1.0)
    stops = np.array([0.0, 0.35, 0.7, 1.0], dtype=float)
    palette = np.array([[253, 231, 37], [53, 183, 121], [49, 104, 142], [68, 1, 84]], dtype=float)
    rgb = np.full((*depth.shape, 3), 28, dtype=np.uint8)
    if np.any(valid):
        tv = t[valid]
        for channel in range(3):
            rgb[valid, channel] = np.interp(tv, stops, palette[:, channel]).astype(np.uint8)
    return Image.fromarray(rgb, mode="RGB")


def _robot_client(ctx: TurnContext[LibraryDeps], body: str, *, acting: bool = False) -> RobotClient:
    """The body's client; one that acts does so as the calling agent, in the run it acts in."""
    deps = ctx.deps
    if acting:
        return RobotClient(deps.session_dir, body, run=deps.run_id, node=deps.node_id)
    return RobotClient(deps.session_dir, body)
