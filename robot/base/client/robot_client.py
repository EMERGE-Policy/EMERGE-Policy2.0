"""`RobotClient`: one body of the robot, as whoever uses it sees it, through the conversation's robot folder.

A client is made for one body and reads and writes that body's folder only: what the body is, its state and
observations (poses in its own frame), and its arms' actions. What it hands back is what was asked for, never
where it lies: an observation's images and depth images, files never rewritten, and the meshes of the body's
grippers come as absolute paths. One of those images leads back to its snapshot: `read_camera` gives the camera that took it as that
snapshot has it, depth image and matrices included, and `locate_pixels` turns pixels of the image into points of
the body's frame with them. `body_names` says which bodies there are.

An action says what an arm is to do, not for how long: the driver works out how many ticks it takes.

Reading needs nothing but the conversation and the body. Holding, releasing and sending act on the robot, so
they need to know who acts: `run` and `node`, written into the body's action.json as the holder of an arm and
the sender of an action; so does `held_without_action`, which asks which arms this node holds. Every method is
one read of the body's folder, or one change to its action.json under its lock, and returns at once: nothing
here waits for the simulation.

    robot = RobotClient(session_dir, "left")                                  # to read
    robot = RobotClient(ctx.session_dir, "left", run=ctx.run_id, node=ctx.node_id)     # to act as well

An action is sent as an action type of the body's and its parameters, as its body.json describes them
(`read_body()`).

The rules it keeps whenever it changes action.json:

    who     holding, releasing and sending need a run and a node                 RobotError
    own     an arm or an action type that is not the body's is refused           BodyViolation
    held    an arm another node of this run holds is not this node's to use      ArmHeld
    busy    an arm with an unfinished action of this run takes no new one        ArmBusy
    whole   a send to several arms adds all of its actions or none: a refusal
            raises inside `ActionFile.edit`, which then writes nothing

Within a conversation one run uses the robot at a time. What a run that has ended left behind (its holders,
its unfinished actions) does not stand in the way of the next one.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import numpy as np

from robot.base.client.action_comparison import compare_lift
from robot.base.errors import ArmBusy, ArmHeld, BodyViolation, RobotError
from robot.base.protocol.actions import Action, ActionFile, Arm, Holder, new_id
from robot.base.protocol.fileio import read_json
from robot.base.protocol.paths import body_dir, body_path, observation_path, robot_dir, snapshot_tick, state_path

# How far around a located pixel, in pixels, the nearest and farthest depth are looked for.
EDGE_RADIUS = 3


def body_names(session_dir: Path | str) -> list[str]:
    """The bodies of the conversation's robot, by name: those its simulation has described. Empty before it has."""
    folder = robot_dir(session_dir)
    if not folder.is_dir():
        return []
    return sorted(body.name for body in folder.iterdir() if body_path(body).is_file())


class RobotClient:
    """`body` of the robot of the conversation in `session_dir`, used by node `node` of run `run` when it acts."""

    def __init__(self, session_dir: Path | str, body: str, run: str | None = None, node: str | None = None) -> None:
        self.session_dir = Path(session_dir).resolve()
        self.body = body
        self.run = run
        self.node = node
        self.folder = body_dir(robot_dir(self.session_dir), body)
        record = read_json(body_path(self.folder))
        if record is None:
            raise RobotError(f"no body {body!r}; the robot's bodies are {body_names(self.session_dir)}")
        # The arms and action types this client may use, as the simulation wrote them at start.
        self._arms: dict[str, str] = record["arms"]
        self._actions: dict[str, str] = record["actions"]

    # -- reading -----------------------------------------------------------------------

    def read_body(self) -> dict[str, Any]:
        """What the body is (body.json): {"base_pose", "arms", "cameras", "actions", "grippers"}, every arm, camera
        and action type with the driver's words for it; nothing of the other bodies.

        "grippers" gives each arm's gripper part by part, {"mesh", "pose", "opening"} as `GripperPart` describes
        them, "mesh" the absolute path of the part's mesh file; empty for an arm whose gripper the driver does not
        describe.
        """
        body = read_json(body_path(self.folder))
        for parts in body["grippers"].values():
            for part in parts:
                part["mesh"] = str(self.session_dir / part["mesh"])
        return body

    def read_state(self, tick: int | None = None) -> dict[str, Any] | None:
        """The latest state, or the one of `tick`: {"tick", "arms": {arm: {"joint_positions", "ee_pose",
        "gripper"}}}, poses in the body's frame. None when there is no such state.

        state.json is written last of its tick, so once it shows a tick, `read_observation(state["tick"])`
        is the observation taken with it.
        """
        return read_json(state_path(self.folder, tick))

    def read_observation(self, tick: int | None = None) -> dict[str, Any] | None:
        """The latest observation, or the one of `tick`: {"tick", "cameras": {camera: {"image", "depth",
        "intrinsics", "extrinsics"}}, "extra"}, every camera this body sees. None when there is no such observation.

        "image" is the absolute path of a JPEG file; "depth" that of the camera's depth image, an .npz file whose
        H×W float32 array "depth" is in metres, NaN where nothing was measured, or None for a camera without
        depth. The extrinsics take the camera's frame (OpenCV's) to the body's; how a pixel and its depth make a
        point is in `protocol.snapshots`, and `locate_pixels` does it.
        """
        observation = read_json(observation_path(self.folder, tick))
        if observation is not None:
            for camera in observation["cameras"].values():
                camera["image"] = str(self.session_dir / camera["image"])
                if camera["depth"] is not None:
                    camera["depth"] = str(self.session_dir / camera["depth"])
        return observation

    def read_camera(self, image: Path | str) -> dict[str, Any]:
        """The camera that took a snapshot's image, as that snapshot's observation has it: {"camera", "image",
        "depth", "intrinsics", "extrinsics"}, "camera" its name and the rest as `read_observation(tick)` gives
        them for that snapshot. A wrist camera moves with its arm: its extrinsics are those of when it took the
        image, never a later snapshot's.

        `image` is the image's absolute path, as `read_observation` gives it. Raises RobotError when it is not a
        camera image of this body's snapshots.
        """
        path = Path(image).resolve()
        tick = snapshot_tick(self.folder, path)
        observation = self.read_observation(tick) if tick is not None else None
        cameras = observation["cameras"] if observation is not None else {}
        camera = next((name for name, entry in cameras.items() if entry["image"] == str(path)), None)
        if camera is None:
            raise RobotError(f"{image} is not a camera image of body {self.body!r}; give one as read_observation gives it")
        return {"camera": camera, **cameras[camera]}

    def compare_action(
        self, images: Sequence[Path | str], arm: str | None = None,
        target_pixels: Sequence[Sequence[float]] | None = None, *, check_release: bool = False,
    ) -> dict[str, Any]:
        """Pair archived observations in time order and compare the chosen arm at the two endpoints."""
        limit = 25 if check_release else 12
        if not 2 <= len(images) <= limit:
            raise RobotError(f"give between 2 and {limit} images in acquisition order")
        ticks: list[int] = []
        first_camera = None
        for image in images:
            path = Path(image).resolve()
            tick = snapshot_tick(self.folder, path)
            camera = self.read_camera(path)["camera"]
            if tick is None or not path.is_file():
                raise RobotError(f"{image} is not an archived image of body {self.body!r}")
            if ticks and (tick <= ticks[-1] or camera != first_camera):
                raise RobotError("use increasing snapshots from the same camera")
            ticks.append(tick)
            first_camera = camera
        result: dict[str, Any] = {"camera": first_camera, "arm": arm, "motion": None}
        if target_pixels is not None and (
            arm is None or len(target_pixels) != 2 or any(len(p) != 2 for p in target_pixels)
        ):
            raise RobotError("matched target pixels need an arm and two [u, v] pairs")
        if arm is not None:
            self._own_arm(arm)
            points = None
            if target_pixels is not None:
                located = [self.locate_pixels(image, [pixel])["points"][0]
                           for image, pixel in zip((images[0], images[-1]), target_pixels, strict=True)]
                if all(p["point"] is not None and p["depth"] > 0 for p in located):
                    points = [p["point"] for p in located]
            before, after = self.read_state(ticks[0]), self.read_state(ticks[-1])
            if before is None or after is None or arm not in before["arms"] or arm not in after["arms"]:
                raise RobotError(f"no archived arm state for {arm!r} at one of the endpoints")
            result["motion"] = compare_lift(before["arms"][arm], after["arms"][arm], points)
            if target_pixels is not None and points is None:
                result["motion"]["lift_evidence"] = "insufficient_target_depth"
        return result

    def locate_pixels(self, image: Path | str, pixels: Sequence[Sequence[float]]) -> dict[str, Any]:
        """Where pixels of a snapshot's camera image lie in the body's frame, by the depth taken with that image.

        `image` is the image's absolute path, as `read_observation` gives it: the depth, intrinsics and extrinsics
        are those `read_camera` gives for it, the same camera's at the same snapshot. A pixel is [u, v]: column u
        from the left, row v from the top, fractions allowed. Returns {"camera", "points"}: for each pixel, in
        order, {"pixel", "point", "depth", "depth_around"}: the point [x, y, z] the depth shows there, metres in
        the body's frame (that of its end-effector poses), or None where nothing was measured; the depth itself;
        and the nearest and farthest depth within EDGE_RADIUS pixels, which differ by centimetres where the pixel
        lies on an edge.

        Raises RobotError when `image` is not a camera image of this body's snapshots, its camera measures no
        depth, or a pixel is outside it.
        """
        entry = self.read_camera(image)
        camera = entry["camera"]
        if entry["depth"] is None:
            raise RobotError(f"camera {camera!r} measures no depth")
        with np.load(entry["depth"]) as archive:
            depth = archive["depth"]
        (fx, _, cx), (_, fy, cy), _ = entry["intrinsics"]
        extrinsics = np.asarray(entry["extrinsics"])
        height, width = depth.shape
        points = []
        for u, v in pixels:
            if not (0 <= u <= width - 1 and 0 <= v <= height - 1):
                raise RobotError(f"pixel {[u, v]} is outside the {width}x{height} image of {camera!r}")
            column, row = round(u), round(v)
            d = float(depth[row, column])
            around = depth[max(row - EDGE_RADIUS, 0):row + EDGE_RADIUS + 1,
                           max(column - EDGE_RADIUS, 0):column + EDGE_RADIUS + 1]
            around = around[np.isfinite(around)]
            point = None
            if np.isfinite(d):
                point = (extrinsics @ [(u - cx) * d / fx, (v - cy) * d / fy, d, 1.0])[:3].tolist()
            points.append({
                "pixel": [u, v],
                "point": point,
                "depth": d if np.isfinite(d) else None,
                "depth_around": [float(around.min()), float(around.max())] if around.size else None,
            })
        return {"camera": camera, "points": points}

    def read_action(self, arm: str) -> dict[str, Any] | None:
        """The arm's current action, or the last one it did, with its status and result; None when it has had none.

        Only the current one: the actions before it are in the body's history.jsonl, for debugging, not for nodes.
        """
        self._own_arm(arm)
        action = ActionFile.read(self.folder).arm(arm).action
        return action.to_json() if action is not None else None

    def held_without_action(self) -> list[str]:
        """The arms of the body this node holds that have no pending or running action, in the body's order.

        The simulation starts no execution while a held arm has no action, so actions sent while this node has
        such an arm, on this body or another, wait for this node itself. Raises RobotError without a run and a
        node.
        """
        self._acting()
        holder = Holder(self.run, self.node)
        return [name for name, arm in ActionFile.read(self.folder).arms.items()
                if arm.holder == holder and (arm.action is None or not arm.action.unfinished)]

    # -- acting -------------------------------------------------------------------------

    def hold(self, arm: str) -> None:
        """Hold `arm`: until it is released, the simulation waits for this node whenever the arm has no action.

        Holding an arm this node already holds does nothing. Raises BodyViolation for an arm that is not the
        body's, and ArmHeld when another node of this run holds it; a holder from another run counts as nobody.
        """
        self._acting()
        self._own_arm(arm)
        with ActionFile.edit(self.folder) as action_file:
            entry = action_file.arm(arm)
            self._refuse_if_held(arm, entry)
            entry.holder = Holder(self.run, self.node)

    def release(self, arm: str) -> None:
        """Let `arm` go once this node will send it nothing more; the simulation stops waiting for it.

        Releasing an arm nobody holds does nothing. Raises BodyViolation for an arm that is not the body's,
        and ArmHeld when another node of this run holds it.
        """
        self._acting()
        self._own_arm(arm)
        with ActionFile.edit(self.folder) as action_file:
            entry = action_file.arm(arm)
            self._refuse_if_held(arm, entry)
            entry.holder = None

    def send_action(self, actions: Mapping[str, Mapping[str, Any]]) -> dict[str, str]:
        """Send actions, {arm: {"action_type": ..., "parameters": {...}}}; "parameters" may be left out.

        Actions sent together start with the same tick. Returns {arm: action id}. Nothing at all is sent
        when one of the arms or action types is not the body's (BodyViolation), when one of the arms is held
        by another node of this run (ArmHeld) or still has an action of this run that has not ended (ArmBusy).
        An unfinished action another run left is replaced.
        """
        self._acting()
        for arm, action in actions.items():
            self._own_arm(arm)
            self._own_action(action["action_type"])
        ids: dict[str, str] = {}
        with ActionFile.edit(self.folder) as action_file:
            for arm, action in actions.items():
                entry = action_file.arm(arm)
                self._refuse_if_held(arm, entry)
                self._refuse_if_busy(arm, entry)
                ids[arm] = new_id()
                entry.action = Action(id=ids[arm], run=self.run, action_type=action["action_type"],
                                      parameters=dict(action.get("parameters", {})))
        return ids

    # -- the rules ---------------------------------------------------------------------

    def _acting(self) -> None:
        if self.run is None or self.node is None:
            raise RobotError(f"acting on body {self.body!r} needs to know who acts: make its client with a run and a node")

    def _own_arm(self, arm: str) -> None:
        if arm not in self._arms:
            raise BodyViolation(f"{arm!r} is not an arm of body {self.body!r}; its arms are {list(self._arms)}")

    def _own_action(self, action_type: str) -> None:
        if action_type not in self._actions:
            raise BodyViolation(f"body {self.body!r} may not send {action_type!r}; its action types are {list(self._actions)}")

    def _refuse_if_held(self, name: str, arm: Arm) -> None:
        holder = arm.holder
        if holder is not None and holder.run == self.run and holder.node != self.node:
            raise ArmHeld(f"{name} is held by {holder.node!r}")

    def _refuse_if_busy(self, name: str, arm: Arm) -> None:
        action = arm.action
        if action is not None and action.unfinished and action.run == self.run:
            raise ArmBusy(f"{name} still has action {action.id} ({action.status})")
