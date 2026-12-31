"""One review: what the actions of one execution did with one body, from the body's snapshots before and after them.

Everything in it is measured, nothing judged: the snapshots' state gives where each end effector and gripper were,
exactly; their depth images give where the scene changed, roughly. Whether that is what the action was meant to do
is for the node that sent it to say. A review has three parts:

    arms     each arm that acted: how far its end effector moved and turned, in its own directions as it stood
             before (forward where the fingers point, left, up: the ego actions' directions); how far it stopped
             from a pose the action sent it to; its gripper's reading before and after, the command when the action
             gave one, and how far apart the fingers' inner faces were (the body's gripper, nodes/gripper.py): as
             they closed, whether they met, on nothing, or stopped short of the command, on something
    scene    in every camera of the body that stood still and measures depth: where, within AROUND of where an end
             effector was or went, the depth changed by more than MOVED, the robot left out (every body's grippers,
             and behind the roots of each one's fingers, within ARM of its axis, the wrist and arm it is on, which
             body.json does not describe): where something left (the surface lies farther now) and where something
             came (nearer now)
    image    those cameras' images before and after, cropped to around the end effectors, side by side: each end
             effector's way as an arrow, the pose it was sent to as a point, where something left and came as boxes

A pose an action was sent to is a parameter in the robot's pose format, seven numbers [x, y, z, qw, qx, qy, qz] the
last four of which are a unit quaternion; the opening it was sent to is a number parameter `gripper`, on the 0 to 1
scale of the readings, as the robot's action types that set the gripper name it. Neither is known of an action that
moves by its own directions (an ego action): its review gives the move in those directions, to hold against what was
asked. Where something left and came are the changed parts of the scene, not objects: an object shifted by less
than its own size shows as two strips at its ends, the middles of which lie about its size apart.

Images are drawn as `image_process` draws them (tools_library/images.py, `compose`); text is written as the tools
write numbers, positions in metres in the body's frame, moves in centimetres, turns in degrees.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image
from robot import RobotClient, body_names
from robot.base.protocol.frames import pose_matrix

from emerge.nodes.gripper import Gripper
from emerge.tools_library import rounded
from emerge.tools_library.files import relative_path
from emerge.tools_library.images import Annotation, Panel, compose

# How far from where an end effector was or went the scene is looked at, metres: what it could have touched.
AROUND = 0.12
# How much the depth must change at a pixel for the scene to have changed there, metres: above the depth's noise.
MOVED = 0.01
# How large a changed part must be to be told, square metres of surface facing the camera: smaller ones are specks.
_LEAST = 2e-4
# How far from a gripper's axis, behind the roots of its fingers, its wrist and arm reach, metres: what is there is
# the robot. What a gripper holds lies between its fingers, in front of their roots.
ARM = 0.10
# How many pixels around where the robot shows its depth is left out: its edges.
_OWN = 1
# How far apart two extrinsics' entries may lie for the camera to have stood still, metres or rotation entries.
_STILL_CAMERA = 1e-4
# How much a gripper's reading must change to have changed, of its 0 to 1 scale.
_READING = 0.02
# How far apart, at most, a gripper's fingers' inner faces are when they met, metres.
_MET = 0.005
# How far above the command a reading stops for the fingers to have stopped short of it, of the 0 to 1 scale.
_SHORT = 0.05
# How far an end effector moves, at least, for its way to be drawn as an arrow rather than a point, metres.
_ARROW = 0.005
# How many changed parts are boxed, each way, at most: the largest.
_BOXES = 3
# The crop around the end effectors: pixels of margin, the least side, and the longest side a panel is scaled to.
_MARGIN = 24
_LEAST_SIDE = 96
_SIDE = 360
# The colours of what is drawn.
_WAY, _SENT, _LEFT, _CAME = "cyan", "yellow", "orange", "magenta"


def review(
    session_dir: Path, body: str, actions: dict[str, dict[str, Any]], before: int, after: int
) -> tuple[str, Image.Image | None]:
    """The review of `actions`, {arm: the arm's action as `RobotClient.read_action` gives it, ended}, which `body`
    did between its snapshots `before` and `after`: its text, and its image (None when no camera of the body stood
    still and measures depth)."""
    robot = RobotClient(session_dir, body)
    record = robot.read_body()
    states = robot.read_state(before), robot.read_state(after)
    observations = robot.read_observation(before), robot.read_observation(after)
    lines = [f"What your action(s) on body {body} did, from its snapshots before and after them:"]
    # Where each end effector was and went, in the body's frame, and the poses the actions sent them to.
    ways: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    sent: dict[str, list[np.ndarray]] = {}
    for arm, action in actions.items():
        start, end = (pose_matrix(state["arms"][arm]["ee_pose"]) for state in states)
        ways[arm] = start, end
        sent[arm] = []
        for value in action.get("parameters", {}).values():
            seven = isinstance(value, list) and len(value) == 7
            seven = seven and all(isinstance(item, (int, float)) and not isinstance(item, bool) for item in value)
            if seven and abs(np.linalg.norm(value[3:]) - 1) < 1e-3:
                sent[arm].append(pose_matrix(value))
        lines.extend(_arm_lines(record, arm, action, states, start, end, sent[arm]))
    panels: list[Panel] = []
    for camera, first in observations[0]["cameras"].items():
        last = observations[1]["cameras"].get(camera)
        if last is None or first["depth"] is None:
            continue
        if not np.allclose(first["extrinsics"], last["extrinsics"], atol=_STILL_CAMERA):
            continue
        scene_lines, scene_panels = _scene(session_dir, camera, (first, last), (before, after), ways, sent)
        lines.extend(scene_lines)
        panels.extend(scene_panels)
    if not panels:
        lines.append("No camera of the body stood still and measures depth: what the scene did is not compared.")
        return "\n".join(lines), None
    lines.append(
        f"The image shows each such camera before and after, cropped to around the end effector: its way as a "
        f"{_WAY} arrow (a point where it stayed), a pose it was sent to as a {_SENT} point, where something left as "
        f"{_LEFT} boxes and where something came as {_CAME} boxes. It shows what changed, not why."
    )
    image, _ = compose(session_dir, panels, columns=2)
    return "\n".join(lines), image


def _arm_lines(
    record: dict[str, Any],
    arm: str,
    action: dict[str, Any],
    states: tuple[dict[str, Any], dict[str, Any]],
    start: np.ndarray,
    end: np.ndarray,
    sent: list[np.ndarray],
) -> list[str]:
    """What one arm did: its action and how it ended, its end effector's move and turn, how far it stopped from the
    poses it was sent to, and its gripper."""
    lines = [f"{arm}: {action['action_type']} {action['status']}: {action['result']}"]
    # The move (cm) and the turn (degrees) in the end effector's own frame as it stood before: forward, left, up.
    # Rounded first, and 0.0 added, so that nothing reads -0.0.
    move = np.round(start[:3, :3].T @ (end[:3, 3] - start[:3, 3]) * 100, 1) + 0.0
    turn = np.round(np.degrees(_rotation_vector(start[:3, :3].T @ end[:3, :3]))) + 0.0
    lines.append(
        f"- its end effector moved {np.linalg.norm(move):.1f} cm: {move[0]:.1f} forward, {move[1]:.1f} left, "
        f"{move[2]:.1f} up, in its own directions as it stood before; it turned {np.linalg.norm(turn):.0f}°: "
        f"{turn[0]:.0f} about its forward axis, {turn[1]:.0f} about its left, {turn[2]:.0f} about its up "
        f"(right-handed); it is now at {rounded(end[:3, 3].tolist())} in the body's frame"
    )
    for pose in sent:
        gap = np.linalg.norm(end[:3, 3] - pose[:3, 3])
        off = np.linalg.norm(_rotation_vector(pose[:3, :3].T @ end[:3, :3]))
        lines.append(
            f"- it stopped {gap * 100:.1f} cm and {np.degrees(off):.0f}° from the pose it was sent to, "
            f"{rounded(pose[:3, 3].tolist())}"
        )
    was, now = (state["arms"][arm]["gripper"] for state in states)
    command = action.get("parameters", {}).get("gripper")
    commanded = isinstance(command, (int, float)) and not isinstance(command, bool)
    words = f"- its gripper read {was:.2f} before and {now:.2f} after"
    if commanded:
        words += f" (it was sent to {command:.2f})"
    parts = record["grippers"][arm]
    if not parts:
        return [*lines, words + "; the robot does not describe its fingers"]
    apart = [Gripper(parts, reading).width for reading in (was, now)]
    words += f"; its fingers' inner faces were {apart[0] * 100:.1f} cm apart, now {apart[1] * 100:.1f}"
    if now < was - _READING:
        if apart[1] <= _MET:
            words += ": they closed until they met, on nothing between them"
        elif commanded and now > command + _SHORT:
            words += (
                f": they closed and stopped short of where they were sent, on something about "
                f"{apart[1] * 100:.1f} cm across between them"
            )
    return [*lines, words]


def _scene(
    session_dir: Path,
    camera: str,
    entries: tuple[dict[str, Any], dict[str, Any]],
    ticks: tuple[int, int],
    ways: dict[str, tuple[np.ndarray, np.ndarray]],
    sent: dict[str, list[np.ndarray]],
) -> tuple[list[str], list[Panel]]:
    """What changed in the scene in one camera that stood still and measures depth, near the end effectors: its
    lines, and its two panels."""
    intrinsics, to_body = np.asarray(entries[0]["intrinsics"]), np.asarray(entries[0]["extrinsics"])
    depths = []
    for entry in entries:
        with np.load(entry["depth"]) as archive:
            depths.append(archive["depth"].astype(float))
    height, width = depths[0].shape
    rows, columns = np.indices((height, width))
    # Each pixel's point at each tick, in the camera's frame and in the body's; NaN where nothing was measured.
    seen = []
    for depth in depths:
        x = (columns - intrinsics[0, 2]) * depth / intrinsics[0, 0]
        y = (rows - intrinsics[1, 2]) * depth / intrinsics[1, 1]
        seen.append(np.stack((x, y, depth), axis=-1))
    clouds = [points @ to_body[:3, :3].T + to_body[:3, 3] for points in seen]
    places = np.array([way[:3, 3] for pair in ways.values() for way in pair])
    near = np.zeros((height, width), bool)
    for cloud in clouds:
        gaps = np.linalg.norm(cloud[:, :, None] - places, axis=-1)
        near |= (np.nan_to_num(gaps, nan=np.inf) < AROUND).any(-1)
    # Where the robot shows at each tick. What left was there before, so it is not the robot of before; what came is
    # there after, so it is not the robot of after: a gripper that went down to an object and back hides it in
    # neither.
    edge = np.ones((2 * _OWN + 1,) * 2, np.uint8)
    own = [
        cv2.dilate(_robot(session_dir, camera, tick, points), edge).astype(bool)
        for tick, points in zip(ticks, seen, strict=True)
    ]
    measured = np.isfinite(depths[0]) & np.isfinite(depths[1]) & (depths[0] > 0) & (depths[1] > 0)
    change = np.where(measured, depths[1] - depths[0], 0.0)
    looked = near & measured
    square = np.ones((3, 3), np.uint8)
    left = (looked & ~own[0] & (change > MOVED)).astype(np.uint8)
    came = (looked & ~own[1] & (change < -MOVED)).astype(np.uint8)
    left = cv2.morphologyEx(left, cv2.MORPH_OPEN, square).astype(bool)
    came = cv2.morphologyEx(came, cv2.MORPH_OPEN, square).astype(bool)
    # Each pixel's share of the surface facing the camera, square metres, at the depth before and after.
    shares = [depth**2 / (intrinsics[0, 0] * intrinsics[1, 1]) for depth in depths]
    sides = {"left": (left, clouds[0], shares[0]), "came": (came, clouds[1], shares[1])}
    areas: dict[str, float] = {}
    middles: dict[str, np.ndarray] = {}
    for side, (mask, cloud, share) in sides.items():
        areas[side] = float(share[mask].sum())
        if areas[side] >= _LEAST:
            middles[side] = cloud[mask].mean(0)
    images = [relative_path(session_dir, entry["image"]) for entry in entries]
    heading = (
        f"{camera} (it stood still; before {images[0]}, after {images[1]}): within {AROUND * 100:.0f} cm of where the "
        f"end effector was and went, the robot's grippers and arms left out,"
    )
    if not middles:
        lines = [f"{heading} the depth changed by more than {MOVED * 100:.0f} cm nowhere larger than a speck."]
    else:
        said = []
        if "left" in middles:
            said.append(
                f"something left about {areas['left'] * 1e4:.0f} cm² around {rounded(middles['left'].tolist())} "
                f"({_LEFT}: the surface there lies farther now)"
            )
        if "came" in middles:
            ends = [end[:3, 3] for _, end in ways.values()]
            nearest = min(np.linalg.norm(middles["came"] - place) for place in ends)
            said.append(
                f"something came over about {areas['came'] * 1e4:.0f} cm² around {rounded(middles['came'].tolist())} "
                f"({_CAME}: nearer now), its middle {nearest * 100:.1f} cm from the end effector after"
            )
        if len(middles) == 2:
            said.append(
                f"the two middles lie {np.linalg.norm(middles['came'] - middles['left']) * 100:.1f} cm apart, "
                f"the one that came {(middles['came'][2] - middles['left'][2]) * 100 + 0.0:.1f} cm higher"
            )
        lines = [f"{heading} the depth changed by more than {MOVED * 100:.0f} cm: " + "; ".join(said)]
    # The panels: the camera before and after, cropped to around the end effectors and what changed.
    to_camera = np.linalg.inv(to_body)
    marks: list[list[Annotation]] = [[], []]
    spots: list[tuple[float, float]] = []
    for arm, (start, end) in ways.items():
        here, there = _pixel(to_camera, intrinsics, start[:3, 3]), _pixel(to_camera, intrinsics, end[:3, 3])
        if here is not None:
            marks[0].append(Annotation(kind="point", points=[list(here)], text=arm, color=_WAY))
            spots.append(here)
        if here is not None and there is not None and np.linalg.norm(end[:3, 3] - start[:3, 3]) >= _ARROW:
            moved = np.linalg.norm(end[:3, 3] - start[:3, 3]) * 100
            marks[1].append(Annotation(kind="arrow", points=[list(here), list(there)], text=f"{moved:.1f} cm",
                                       color=_WAY))
        elif there is not None:
            marks[1].append(Annotation(kind="point", points=[list(there)], text=arm, color=_WAY))
        if there is not None:
            spots.append(there)
        for pose in sent[arm]:
            target = _pixel(to_camera, intrinsics, pose[:3, 3])
            if target is not None:
                marks[1].append(Annotation(kind="point", points=[list(target)], text="sent", color=_SENT))
                spots.append(target)
    for index, (side, color) in enumerate((("left", _LEFT), ("came", _CAME))):
        if side not in middles:
            continue
        _, _, stats, _ = cv2.connectedComponentsWithStats(sides[side][0].astype(np.uint8), connectivity=8)
        for label in np.argsort(-stats[1:, cv2.CC_STAT_AREA])[:_BOXES] + 1:
            x, y, w, h = (int(value) for value in stats[label, :4])
            marks[index].append(Annotation(kind="box", points=[[x, y], [x + w, y + h]], color=color))
            spots.extend([(x, y), (x + w, y + h)])
    found = np.flatnonzero(near.any(0)), np.flatnonzero(near.any(1))
    xs = [*(found[0][[0, -1]].tolist() if found[0].size else []), *(x for x, _ in spots)]
    ys = [*(found[1][[0, -1]].tolist() if found[1].size else []), *(y for _, y in spots)]
    crop = _crop(xs, ys, width, height)
    scale = _SIDE / max(crop[2] - crop[0], crop[3] - crop[1])
    panels = [
        Panel(image=images[index], crop=crop, scale=scale, annotations=marks[index], label=f"{camera} {when}")
        for index, when in enumerate(("before", "after"))
    ]
    return lines, panels


def _robot(session_dir: Path, camera: str, tick: int, points: np.ndarray) -> np.ndarray:
    """Where `camera` sees the robot at `tick`, `points` being what it saw then (H×W×3, in its own frame): every
    body's grippers, as body.json describes them and that tick's state places them, and behind the roots of each
    one's fingers, within ARM of its axis, the wrist and arm it is on. An H×W mask, 1 where it does."""
    shape = points.shape[:2]
    shown = np.zeros(shape, np.uint8)
    for name in body_names(session_dir):
        robot = RobotClient(session_dir, name)
        entry = robot.read_observation(tick)["cameras"].get(camera)
        if entry is None:
            continue
        grippers = robot.read_body()["grippers"]
        to_camera = np.linalg.inv(np.asarray(entry["extrinsics"]))
        for arm, state in robot.read_state(tick)["arms"].items():
            if not grippers[arm]:
                continue
            at = to_camera @ pose_matrix(state["ee_pose"])
            gripper = Gripper(grippers[arm], state["gripper"])
            shown |= (gripper.raster(*shape, np.asarray(entry["intrinsics"]), at)[0] >= 0).astype(np.uint8)
            # In the gripper's own frame the wrist and arm reach back from the fingers' roots, along -x, where the
            # space between the fingers ends. NaN points are nowhere.
            local = (points - at[:3, 3]) @ at[:3, :3]
            with np.errstate(invalid="ignore"):
                behind = local[..., 0] < gripper.between[0, 0]
                shown |= (behind & (np.hypot(local[..., 1], local[..., 2]) < ARM)).astype(np.uint8)
    return shown


def _crop(xs: list[float], ys: list[float], width: int, height: int) -> list[int]:
    """A crop box [left, top, right, bottom] of a width×height image around the pixels at `xs`, `ys`: with _MARGIN
    around them, at least _LEAST_SIDE a side, inside the image; the whole image when there are none."""
    if not xs:
        return [0, 0, width, height]
    box = []
    for low, high, size in ((min(xs), max(xs), width), (min(ys), max(ys), height)):
        side = min(size, max(high - low + 2 * _MARGIN, _LEAST_SIDE))
        start = int(np.clip((low + high) / 2 - side / 2, 0, size - side))
        box.append((start, int(min(size, start + side))))
    (left, right), (top, bottom) = box
    return [left, top, right, bottom]


def _pixel(to_camera: np.ndarray, intrinsics: np.ndarray, point: np.ndarray) -> tuple[float, float] | None:
    """Where a camera with `intrinsics`, `to_camera` taking the body's frame to its own, sees `point`; None for a
    point behind it."""
    x, y, z = to_camera[:3, :3] @ point + to_camera[:3, 3]
    if z <= 0:
        return None
    return float(intrinsics[0, 0] * x / z + intrinsics[0, 2]), float(intrinsics[1, 1] * y / z + intrinsics[1, 2])


def _rotation_vector(rotation: np.ndarray) -> np.ndarray:
    """The axis of a rotation matrix, as long as its angle in radians."""
    vector, _ = cv2.Rodrigues(rotation)
    return vector.ravel()
