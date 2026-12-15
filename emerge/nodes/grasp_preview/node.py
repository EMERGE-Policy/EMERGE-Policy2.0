"""The `grasp_preview` node type: grasps of an object, worked out from one camera image and drawn on that image.

It works for the operating nodes (`robot_agent`) the main agent connects to it, which ask when they want a preview,
not at every snapshot. A request names a body, arm, snapshot image and either an object or a proposed end-effector
pose. A supplied pose is drawn directly on any depth camera's image using that snapshot's camera-to-body matrix.
Only finding grasps by object name needs the arm's wrist camera, identified by its description in body.json.

Finding grasps by name takes two calls to the model services (model_services/):

    1. SAM3 finds the object in the image; its best instance is the target. Its outline is cut where the depth
       jumps, and only its largest piece kept: an outline spilling over the object's edge onto what lies behind or
       in front of it is left out.
    2. The depth of that snapshot makes points, in the camera's frame, of the target and what lies around it, and
       GraspNet proposes grasps of a parallel gripper on them. Where the body's own grippers show, drawn where that
       snapshot's state has them, is left out: they move with the arms and are nothing to run into.
    3. Kept are the grasps on the target (their points, at the surface of what they grasp, near the target's points)
       that the arm's gripper, wide open as body.json describes it, opens wide enough for, takes without running
       into what the depth shows, from PREGRASP behind the grasp on in, and that close on the target; of those near
       each other only the best stays, and the best CANDIDATES remain.
    4. Each is turned into the end effector's pose in the body's frame, the wrist camera's side up, with its
       pregrasp pose; and drawn on the camera's image, as it is: the gripper as a translucent blue ghost where it
       would close (gripper.py), the target outlined.

The answer is one message back to the node that asked: its text gives the poses, and its ref, under `previews` with
the request's seq as key, holds the image. A request it cannot answer (a pose out of view, no camera depth,
an arm without a described gripper, a model service down or loading, no target found, no grasp left) gets a message
saying why all the same, so the asking node never waits for nothing; the image then shows what SAM3 found, if
anything. Requests are answered one at a time, in order. The node ends once every node connected to it has ended.
"""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel, Field, FiniteFloat, model_validator

from model_services import ModelClient, ServiceError, graspnet_server, sam3_server
from robot import RobotClient, RobotError
from robot.base.protocol.frames import matrix_pose, pose_matrix
from robot.base.protocol.paths import snapshot_tick

from emerge.exceptions import NodeError
from emerge.graph.node import Node, NodeContext, Outcome
from emerge.graph.messages import Ref
from emerge.nodes.grasp_preview.gripper import Gripper
from emerge.tools_library import DECIMALS, rounded

# How many grasps a preview shows at most.
CANDIDATES = 3
# How far behind a grasp its pregrasp pose is, back along the fingers, metres: where the gripper comes in from.
PREGRASP = 0.08
# How far around the target's box the points given to GraspNet reach, in parts of the box's own width and height.
_AROUND = 0.5
# How far from the target's middle the points the gripper is checked against reach, metres: all it can touch.
_REACH = 0.3
# The side of the cubes points are thinned to before checking, metres: one point a cube.
_VOXEL = 0.005
# How many of those points the gripper may touch, and at least close on, for a grasp to be kept.
_TOUCH = 2
_HOLD = 5
# How near two grasps are for only the better one to be kept: their points in metres, their turns in radians.
_NEAR = 0.03
_TURN = np.radians(30)
# How near a grasp's point comes to one of the target's points for the grasp to be on the target, metres.
_ON_TARGET = 0.015
# How many pixels around where the body's own grippers show depth is left out: their edges.
_OWN = 3
# How far apart the depths within a pixel's 3×3 neighbourhood may lie on one surface, metres: farther apart, one thing
# lies in front of another there.
_JUMP = 0.01
# How many times the image's size the gripper and the outline are drawn at, before the image is brought back to its
# own size: smooth edges.
_SCALE = 2
# How the preview image's parts are drawn.
_TARGET = (255, 64, 255)
_FONT = ImageFont.load_default(size=22)
_BACKGROUND = "#202020"


class GraspPreviewNode(Node):
    name = "grasp_preview"
    description = (
        "Draws a proposed end-effector pose on a depth camera image, or works out grasps by name and draws them on "
        "the image of the arm's wrist camera it asked about: it finds the object by the node's words (SAM3), proposes "
        "grasps from the image's depth (GraspNet), keeps those the arm's gripper opens wide enough for and takes "
        "without running into what the camera sees, and sends back the best few as end-effector and pregrasp poses "
        "with the image, each grasp drawn as the open gripper. Place one beside a robot_agent node that is to grasp "
        "something, and connect the two. It moves nothing, calls no model of its own, waits for requests, and ends "
        "with done once every node connected to it has ended."
    )
    acts_on_environment = False
    # done: every node connected to it has ended, and it answered what they asked while they ran.
    outcomes = ("done",)

    class Request(BaseModel):
        """Give exactly one of pose and target. A pose previews the open gripper on any depth camera image, with
        its fingertip span and approach direction. This checks neither reachability nor collisions. A target asks
        for grasps on the arm's wrist image. SAM3 finds the object by your words; GraspNet proposes
        grasps from the image's depth; kept are those the arm's gripper opens wide enough for and, wide open, takes
        without running into what the camera saw, coming in straight from a pregrasp pose behind the grasp. The best
        few come back in one message, usually within seconds: the image with the object outlined in magenta and each
        grasp drawn as the open gripper where it would close, numbered; and for each, the end effector's grasp pose
        and its pregrasp pose, in the body's frame, as move_ee takes them. When none is left, or the object is not
        found, the message says why. The grasps fit what the image shows of the object and its surroundings: what
        the camera did not see is neither grasped nor avoided. So before asking, have the object as whole as you can
        in the wrist camera's view, not largely hidden and not half off the edge of the image, moving the arm first
        if need be. The poses hold while the object stays where it was, wherever the arm moves meanwhile."""

        body: str = Field(description="The body whose camera took the image and whose arm is to grasp.")
        arm: str = Field(description="The arm to grasp with, one of the body's.")
        image: str = Field(
            description="A depth camera image path from read_observation or send_action. Use the arm's wrist for target."
        )
        target: str | None = Field(
            default=None, min_length=1,
            description='The object, named in a few words as it looks in the image: "white bottle", "the red cup\'s '
            'handle".'
        )
        pose: list[FiniteFloat] | None = Field(
            default=None, min_length=7, max_length=7,
            description="End-effector pose in the body's frame as for move_ee, [x, y, z, qw, qx, qy, qz], metres.",
        )

        @model_validator(mode="after")
        def _check_request(self) -> GraspPreviewNode.Request:
            if (self.pose is None) == (self.target is None):
                raise ValueError("give exactly one of pose and target")
            if self.pose is not None and not any(self.pose[3:]):
                raise ValueError("pose needs a nonzero quaternion")
            return self

    async def run(self, ctx: NodeContext) -> Outcome:
        sam3 = ModelClient(sam3_server.DESCRIPTOR)
        graspnet = ModelClient(graspnet_server.DESCRIPTOR)
        answered = 0
        try:
            async for message in ctx.iter_messages():
                text, image = await _preview(ctx, self.Request.model_validate(message.data), sam3, graspnet)
                refs = []
                if image is not None:
                    ref = Ref(
                        producer=ctx.node_id, producer_instance=ctx.instance_id, folder="previews", key=str(message.seq)
                    )
                    folder = ctx.ref_dir(ref)
                    folder.mkdir(parents=True, exist_ok=True)
                    image.save(folder / "preview.png")
                    refs.append(ref)
                try:
                    await ctx.send_message(message.sender, text=text, refs=refs)
                except NodeError:
                    # The node that asked has ended meanwhile, or was disconnected: nothing is left to take the answer.
                    continue
                answered += 1
        finally:
            await sam3.close()
            await graspnet.close()
        return Outcome("done", f"answered {answered} request(s); every node connected to it has ended")


async def _preview(
    ctx: NodeContext, request: GraspPreviewNode.Request, sam3: ModelClient, graspnet: ModelClient
) -> tuple[str, Image.Image | None]:
    """The answer to one request: its text, and the preview image, if there is anything to show."""
    body, arm, path, target = request.body, request.arm, request.image, request.target
    subject = repr(target) if request.pose is None else f"pose {request.pose}"
    heading = f"Grasp preview of {path} for {subject}, arm {arm} of body {body}"
    try:
        robot = RobotClient(ctx.session_dir, body)
        camera = robot.read_camera(ctx.session_dir / path)
    except RobotError as e:
        return f"{heading} could not be made: {e}", None
    record = robot.read_body()
    grippers = record["grippers"]
    if arm not in grippers:
        return f"{heading} could not be made: body {body!r} has no arm {arm!r}; its arms are {list(grippers)}.", None
    # Which camera is on the arm's wrist, body.json says only in words: in the camera's description.
    wrist = [name for name, words in record["cameras"].items() if f"on the wrist of {arm}" in words]
    if request.pose is None and camera["camera"] not in wrist:
        return (
            f"{heading} could not be made: finding grasps by name requires an image of the arm's wrist camera "
            f"({', '.join(wrist) or 'it has none'}), not of {camera['camera']!r}.",
            None,
        )
    if camera["depth"] is None:
        return f"{heading} could not be made: its camera {camera['camera']!r} measures no depth.", None
    if not grippers[arm]:
        return f"{heading} could not be made: the robot does not describe the gripper of arm {arm!r}.", None
    rgb = np.asarray(Image.open(camera["image"]).convert("RGB"))
    with np.load(camera["depth"]) as archive:
        depth = archive["depth"]
    intrinsics, to_body = np.asarray(camera["intrinsics"]), np.asarray(camera["extrinsics"])
    gripper = Gripper(grippers[arm], 1.0)
    if request.pose is not None:
        pose = np.linalg.inv(to_body) @ pose_matrix(request.pose)
        drawn = gripper.draw_pose(rgb, depth, intrinsics, pose, PREGRASP)
        if drawn is None:
            return f"{heading}: the fingertip midpoint is outside the camera view or too close to project.", None
        return (
            f"{heading}: open gripper in blue, fainter behind measured surfaces. Yellow spans the fingertips. "
            "The orange arrow points from pregrasp to grasp when the approach projects to a visible length. "
            "Only a projection. Reachability and collisions have not been checked.",
            Image.fromarray(drawn),
        )
    state = robot.read_state(snapshot_tick(robot.folder, Path(camera["image"])))
    # Every pixel's point in the camera's frame, where the depth measured one and saw no gripper of the body's own:
    # those move with the arms, and are no obstacle to a grasp.
    rows, columns = np.indices(depth.shape)
    x = (columns - intrinsics[0, 2]) * depth / intrinsics[0, 0]
    y = (rows - intrinsics[1, 2]) * depth / intrinsics[1, 1]
    cloud = np.stack((x, y, depth), axis=-1)
    own = np.zeros(depth.shape, np.uint8)
    for name, parts in grippers.items():
        if parts:
            at = np.linalg.inv(to_body) @ pose_matrix(state["arms"][name]["ee_pose"])
            own |= Gripper(parts, state["arms"][name]["gripper"]).raster(*depth.shape, intrinsics, at)[0] >= 0
    own = cv2.dilate(own, np.ones((2 * _OWN + 1,) * 2, np.uint8)).astype(bool)
    measured = np.isfinite(depth) & (depth > 0) & ~own
    try:
        found = await sam3.infer({"image": rgb, "prompt": target})
        if not len(found["scores"]):
            return (
                f"{heading}: SAM3 found no {target!r} in the image. Name it as it looks, or ask from an image that "
                "shows it.",
                None,
            )
        # SAM3's outline can spill over the object's edge onto what lies behind or in front of it, where the depth
        # jumps: cut it there, and keep its largest piece.
        filled = np.where(measured, depth, 0).astype(np.float32)
        square = np.ones((3, 3), np.uint8)
        smooth = cv2.dilate(filled, square) - cv2.erode(filled, square) < _JUMP
        pieces, labels, stats, _ = cv2.connectedComponentsWithStats(
            (found["masks"][0] & measured & smooth).astype(np.uint8), connectivity=4
        )
        if pieces == 1:
            return f"{heading}: SAM3 found it, but the depth measured nothing of it inside its edges.", None
        mask = labels == 1 + np.argmax(stats[1:, cv2.CC_STAT_AREA])
        x0, y0, x1, y1 = found["boxes"][0]
        grow_x, grow_y = (x1 - x0) * _AROUND, (y1 - y0) * _AROUND
        around = np.zeros_like(measured)
        around[max(0, int(y0 - grow_y)):int(y1 + grow_y) + 1, max(0, int(x0 - grow_x)):int(x1 + grow_x) + 1] = True
        proposals = await graspnet.infer({"points": cloud[around & measured].astype(np.float32)})
    except ServiceError as e:
        return f"{heading} could not be made: {e}", None
    found_text = f"SAM3 found it (score {found['scores'][0]:.{DECIMALS}f}), outlined in magenta"
    poses, scores, widths, counts = _choose(gripper, proposals, cloud, measured, mask, to_body)
    image = _draw(rgb, depth, intrinsics, mask, gripper, poses)
    on_target, too_wide, runs_into, closes_on_nothing = counts
    dropped = (
        f"{too_wide} need the fingers wider apart than their {gripper.width:.{DECIMALS}f} m, {runs_into} would run "
        f"into something on the way in, {closes_on_nothing} would close on nothing"
    )
    if not len(poses):
        return (
            f"{heading}: {found_text}, but of GraspNet's {on_target} grasps on it none is left: {dropped}. Ask from "
            "an image where more of the object shows, or from where the space around it shows better, or name a "
            "narrower part of it.",
            image,
        )
    lines = [
        f"{heading}: {found_text}. Of GraspNet's {on_target} grasps on it, {dropped}; the best {len(poses)} of the "
        "rest that differ, numbered as in the image, each drawn as the open gripper where it would close:"
    ]
    for number, (pose, score, width) in enumerate(zip(to_body @ poses, scores, widths, strict=True), start=1):
        behind = pose.copy()
        behind[:3, 3] -= PREGRASP * pose[:3, 0]
        lines.append(
            f"{number}. grasp {rounded(matrix_pose(pose))}; "
            f"pregrasp {rounded(matrix_pose(behind))}; "
            f"score {score:.{DECIMALS}f}; GraspNet reckons the fingers close on about {width:.{DECIMALS}f} m of it"
        )
    lines.append(
        f"Poses are the end effector's, in body {body}'s frame, as move_ee takes them; a pregrasp pose lies "
        f"{PREGRASP * 100:.0f} cm behind its grasp, back along the fingers: from the pregrasp, the grasp is "
        f"{PREGRASP * 100:.0f} cm straight ahead, where the fingers point. They hold while the object stays where it "
        "is. Scores only rank these grasps against each other."
    )
    return "\n".join(lines), image


def _choose(
    gripper: Gripper,
    proposals: dict[str, np.ndarray],
    cloud: np.ndarray,
    measured: np.ndarray,
    mask: np.ndarray,
    to_body: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, tuple[int, int, int, int]]:
    """The grasps a preview shows, best first: the end effector's poses in the camera's frame (C×4×4), their scores
    and widths; and how many grasps were on the target, and of those how many the gripper does not open wide enough
    for, how many more would run into something, and how many more would close on nothing."""
    rotations, translations = proposals["rotations"], proposals["translations"]
    target = _thinned(cloud[mask])
    # A grasp's point lies at the surface of what it grasps: near one of the target's points, it grasps the target.
    # Squared distances from every grasp point to every target point, as |a|² + |b|² - 2a·b.
    gaps = (translations**2).sum(1)[:, None] + (target**2).sum(1)[None] - 2 * translations @ target.T
    on_target = np.flatnonzero(gaps.min(1) < _ON_TARGET**2)
    # The end effector sits where the fingertips, `depth` past the grasp point, end; its axes are the grasp's. The
    # wrist camera is on the gripper's +z side: of the two ways round a two-finger grasp, the one with +z up.
    poses = np.tile(np.eye(4), (len(on_target), 1, 1))
    poses[:, :3, :3] = rotations[on_target]
    reach = proposals["depths"][on_target] - gripper.tip
    poses[:, :3, 3] = translations[on_target] + reach[:, None] * rotations[on_target, :, 0]
    downward = (to_body[:3, :3] @ poses[:, :3, 2].T)[2] < 0
    poses[downward, :3, 1:3] *= -1
    near = measured & (np.linalg.norm(cloud - target.mean(0), axis=-1) < _REACH)
    runs_into, closes_on = gripper.check(poses, _thinned(cloud[near]), target, PREGRASP)
    # GraspNet's width is how far apart it reckons the fingers have to be; one the gripper does not open to is out of
    # reach.
    too_wide = proposals["widths"][on_target] > gripper.width
    collides = (runs_into > _TOUCH) & ~too_wide
    empty = (closes_on < _HOLD) & ~too_wide & ~collides
    kept: list[int] = []
    for index in np.argsort(-proposals["scores"][on_target]):
        if too_wide[index] or collides[index] or empty[index]:
            continue
        # The cosine of the turn between two grasps' orientations, from the trace of one turned into the other.
        cosines = [(np.trace(poses[index, :3, :3].T @ poses[other, :3, :3]) - 1) / 2 for other in kept]
        apart = [np.linalg.norm(poses[index, :3, 3] - poses[other, :3, 3]) for other in kept]
        if all(distance >= _NEAR or cosine < np.cos(_TURN) for distance, cosine in zip(apart, cosines, strict=True)):
            kept.append(int(index))
        if len(kept) == CANDIDATES:
            break
    chosen = on_target[kept]
    counts = (len(on_target), int(too_wide.sum()), int(collides.sum()), int(empty.sum()))
    return poses[kept], proposals["scores"][chosen], proposals["widths"][chosen], counts


def _draw(
    rgb: np.ndarray, depth: np.ndarray, intrinsics: np.ndarray, mask: np.ndarray, gripper: Gripper, poses: np.ndarray
) -> Image.Image:
    """The preview image: the camera's image, at its own size, with the target outlined; once per grasp, numbered,
    one under another, with the gripper drawn there; without grasps, once with the target outlined alone."""
    height, width = rgb.shape[:2]
    canvas = cv2.resize(rgb, (width * _SCALE, height * _SCALE), interpolation=cv2.INTER_LINEAR)
    target = cv2.resize(mask.astype(np.uint8), (width * _SCALE, height * _SCALE), interpolation=cv2.INTER_NEAREST)
    contours, _ = cv2.findContours(target, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    cv2.drawContours(canvas, contours, -1, _TARGET, 2 * _SCALE, cv2.LINE_AA)
    if not len(poses):
        return Image.fromarray(cv2.resize(canvas, (width, height), interpolation=cv2.INTER_AREA))
    band = _FONT.size + 12
    preview = Image.new("RGB", (width, len(poses) * (band + height)), _BACKGROUND)
    pen = ImageDraw.Draw(preview)
    for number, pose in enumerate(poses, start=1):
        drawn = cv2.resize(gripper.draw(canvas, depth, intrinsics, pose), (width, height), interpolation=cv2.INTER_AREA)
        y = (number - 1) * (band + height)
        pen.text((8, y + 6), f"{number}", fill="white", font=_FONT)
        preview.paste(Image.fromarray(drawn), (0, y + band))
    return preview


def _thinned(points: np.ndarray) -> np.ndarray:
    """`points`, one in each _VOXEL cube they fall in."""
    _, first = np.unique(np.floor(points / _VOXEL).astype(np.int64), axis=0, return_index=True)
    return points[first]
