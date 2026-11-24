"""Taking a snapshot from a driver, and writing it body by body: two halves, on two threads.

`take` makes every driver call, one after another, on the simulation thread while the world stands still,
and keeps the answers as copies that no longer touch the simulator (a `Moment`): the arms, the cameras and the
task's episode, all of one tick. `take_images` takes the
images alone, the same way: all the videos need of a tick (`recorder`). What each call returns is the
driver's contract (`RobotDriver`); it is not checked again here.

`cut` runs on the writer thread (`simulation.writer`): it turns a moment into files (numpy arrays into plain
lists, images into JPEG files, depth images into compressed .npz files that keep every value) and gives each
body its own view of them, by the manifest: its arms, the cameras it sees, poses in its own frame, the `extra`
fields it may see. Nothing of another body's goes into a body's files. It never calls the driver. The moment's
episode goes to status.json as it is (`snapshots.publish_all`), in no body's files.
"""

from __future__ import annotations

import io
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from robot.base.protocol.fileio import write_bytes
from robot.base.protocol.frames import matrix_to_body, pose_to_body
from robot.base.protocol.manifest import Manifest
from robot.base.protocol.paths import body_dir, depth_path, image_path
from robot.base.protocol.snapshots import ArmState, Camera, Episode, Observation, Snapshot, State
from robot.base.simulation.driver import RobotDriver

@dataclass(frozen=True)
class Moment:
    """What the driver said at one tick, in the world frame: copies, safe to hand to another thread."""

    tick: int
    arms: dict[str, ArmState]
    images: dict[str, np.ndarray]
    # Of the cameras that measure depth only.
    depths: dict[str, np.ndarray]
    intrinsics: dict[str, Any]
    extrinsics: dict[str, Any]
    extra: dict[str, Any]
    episode: Episode


def take(driver: RobotDriver, manifest: Manifest, tick: int) -> Moment:
    """Every arm and every camera of `tick`, and the task's episode, all of this moment. Driver calls only; nothing
    is written."""
    arms = {
        arm: ArmState(
            joint_positions=_floats(driver.get_joint_positions(arm)),
            ee_pose=_floats(driver.get_ee_pose(arm)),
            gripper=float(driver.get_gripper(arm)),
        )
        for arm in manifest.arms
    }
    images, depths = take_images(driver, manifest), driver.get_depths()
    end_reason, step_limit = driver.get_end_reason(), driver.get_step_limit()
    return Moment(
        tick=tick,
        arms=arms,
        images=images,
        depths={camera: np.array(depths[camera], dtype=np.float32) for camera in manifest.cameras if camera in depths},
        intrinsics={camera: _floats(driver.get_intrinsics(camera)) for camera in manifest.cameras},
        extrinsics={camera: _floats(driver.get_extrinsics(camera)) for camera in manifest.cameras},
        extra=deepcopy(dict(driver.get_extra())),
        episode=Episode(
            score=float(driver.get_score()),
            success=bool(driver.is_success()),
            ended=end_reason is not None,
            end_reason=end_reason,
            steps=int(driver.get_steps()),
            step_limit=None if step_limit is None else int(step_limit),
        ),
    )


def take_images(driver: RobotDriver, manifest: Manifest) -> dict[str, np.ndarray]:
    """Every camera's image of this moment, by camera: copies, safe to hand to another thread."""
    images = driver.get_images()
    # Copied: the driver may hand out a buffer the simulator writes into on the next tick.
    return {camera: np.array(images[camera], copy=True) for camera in manifest.cameras}


def cut(
    moment: Moment, manifest: Manifest, *, folder: Path, session_dir: Path, jpeg_quality: int
) -> dict[str, Snapshot]:
    """Every body's snapshot of the moment, by body. Their images and depth images are written under each body's
    obs/<tick>/ here; the rest is not. Each is encoded once, however many bodies see it."""
    jpegs: dict[str, bytes] = {}
    for camera, image in moment.images.items():
        buffer = io.BytesIO()
        Image.fromarray(image).save(buffer, format="JPEG", quality=jpeg_quality)
        jpegs[camera] = buffer.getvalue()
    npzs: dict[str, bytes] = {}
    for camera, depth in moment.depths.items():
        buffer = io.BytesIO()
        np.savez_compressed(buffer, depth=depth)
        npzs[camera] = buffer.getvalue()
    snapshots: dict[str, Snapshot] = {}
    for body in manifest.bodies.values():
        base = body.base_pose
        state = State(moment.tick, {
            arm: ArmState(
                joint_positions=moment.arms[arm].joint_positions,
                ee_pose=pose_to_body(base, moment.arms[arm].ee_pose),
                gripper=moment.arms[arm].gripper,
            )
            for arm in body.arms
        })
        recorded: dict[str, Camera] = {}
        for camera in body.cameras:
            path = image_path(body_dir(folder, body.name), moment.tick, camera)
            write_bytes(path, jpegs[camera])
            depth = None
            if camera in npzs:
                depth = depth_path(body_dir(folder, body.name), moment.tick, camera)
                write_bytes(depth, npzs[camera])
            recorded[camera] = Camera(
                image=path.relative_to(session_dir).as_posix(),
                depth=None if depth is None else depth.relative_to(session_dir).as_posix(),
                intrinsics=moment.intrinsics[camera],
                extrinsics=matrix_to_body(base, moment.extrinsics[camera]),
            )
        visible = {key: value for key, value in moment.extra.items() if key in body.extra}
        snapshots[body.name] = Snapshot(state, Observation(moment.tick, recorded, visible))
    return snapshots


def _floats(value: Any) -> Any:
    """A numpy array (or anything array-like) as nested lists of plain floats, which JSON can hold."""
    return np.asarray(value, dtype=float).tolist()
