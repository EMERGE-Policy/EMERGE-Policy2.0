"""Optional CPU contact experiment. Run python -m tests.before_after.physics OUTPUT_DIRECTORY.

MuJoCo integrates the finger contacts. A fixed pinhole camera casts rays against the physical
geometry and shades the target with a deterministic surface pattern. Only RGB, optical depth,
calibration and the measured arm state reach the node. The independent evaluator keeps cube poses.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import platform
import time
from pathlib import Path
from typing import Any

import cv2
import mujoco as mj
import numpy as np
import trimesh

from emerge.nodes.before_after import BeforeAfterNode
from robot import GripperPart, RobotClient
from robot.base.protocol.manifest import Manifest
from tests.before_after.fixture import Pipe, ScriptedDriver, execute, start

# Gravity, friction and finite actuator gains are active throughout. No weld, teleport or grasp flag.
_SCENE = """
<mujoco>
  <option timestep="0.001" cone="elliptic" integrator="implicitfast" iterations="80" impratio="5"/>
  <default>
    <geom type="box" friction="1.2 0.01 0.001" solref="0.005 1"/>
    <joint damping="1"/>
  </default>
  <worldbody>
    <geom name="table" pos="0 0 -0.02" size="0.5 0.4 0.02"/>
    <body name="block" pos="-0.035 {offset} 0.0251">
      <freejoint/>
      <geom name="target" size="0.043 0.026 0.025" mass="{mass}"/>
    </body>
    <body name="hand" pos="-0.035 0 0.027" gravcomp="1">
      <inertial pos="0 0 0" mass="0.4" diaginertia="0.01 0.01 0.01"/>
      <joint name="x" type="slide" axis="1 0 0"/>
      <joint name="z" type="slide" axis="0 0 1"/>
      <body name="top" pos="0 0.006 0" gravcomp="1">
        <joint name="a" type="slide" axis="0 1 0" range="0 0.055"/>
        <geom name="upper" size="0.026 0.006 0.023" mass="0.04"/>
      </body>
      <body name="bottom" pos="0 -0.006 0" gravcomp="1">
        <joint name="b" type="slide" axis="0 -1 0" range="0 0.055"/>
        <geom name="lower" size="0.026 0.006 0.023" mass="0.04"/>
      </body>
    </body>
  </worldbody>
  <actuator>
    <position joint="x" kp="5000" kv="80"/>
    <position joint="z" kp="5000" kv="80"/>
    <position joint="a" kp="280" kv="6"/>
    <position joint="b" kp="280" kv="6"/>
  </actuator>
</mujoco>
"""
_WIDTH, _HEIGHT, _FOCAL = 480, 320, 990.0
_EYE = np.array([0.0, 0.0, 0.80])


class Bench(ScriptedDriver):
    """A two-axis carriage and two position-controlled fingers, in metres."""

    def __init__(self, folder: Path, offset: float, mass: float, seed: int, friction: float) -> None:
        super().__init__()
        self.model = mj.MjModel.from_xml_string(_SCENE.format(offset=offset, mass=mass))
        self.seed = seed
        for name in ("upper", "lower", "target"):
            self.model.geom(name).friction[0] = friction
        self.d = mj.MjData(self.model)
        self.d.qpos[-2:] = self.d.ctrl[-2:] = 0.055
        self.mesh = folder / "finger.stl"
        self.mesh.write_bytes(trimesh.creation.box([0.052, 0.012, 0.046]).export(file_type="stl"))
        self.depth = np.zeros((_HEIGHT, _WIDTH), np.float32)
        self.origin = self.d.ctrl.copy()
        mj.mj_step(self.model, self.d, nstep=300)
        mj.mj_forward(self.model, self.d)

    def arms(self) -> dict[str, str]:
        return {"left_arm": "Bench, opposing parallel fingers with an 11 cm full opening"}

    def gripper(self, arm: str) -> list[GripperPart]:
        return [GripperPart(self.mesh, (0, 0.006 * sign, 0, 1, 0, 0, 0), (0, 0.055 * sign, 0))
                for sign in (-1, 1)]

    def cameras(self) -> dict[str, str]:
        return {"cam_head": "fixed top view"}

    def manifest(self) -> Manifest:
        return Manifest.from_json({"bodies": {"left": {"arms": ["left_arm"], "cameras": ["cam_head"]}}})

    def get_ee_pose(self, arm: str) -> list[float]:
        return [*self.d.body("hand").xpos.tolist(), 1.0, 0.0, 0.0, 0.0]

    def get_joint_positions(self, arm: str) -> list[float]:
        # The slide coordinates are linear, not rotary joints.
        return []

    def get_gripper(self, arm: str) -> float:
        return float(np.clip(self.d.qpos[-2:].mean() / 0.055, 0, 1))

    def get_extrinsics(self, camera: str) -> np.ndarray:
        transform = np.diag([1.0, -1.0, -1.0, 1.0])
        transform[:3, 3] = _EYE
        return transform

    def get_intrinsics(self, camera: str) -> np.ndarray:
        return np.array([[_FOCAL, 0, _WIDTH / 2], [0, _FOCAL, _HEIGHT / 2], [0, 0, 1]])

    def get_images(self) -> dict[str, np.ndarray]:
        """An analytic RGB-D sensor using the physics engine's ray intersections, with no GPU renderer."""
        y, x = np.indices((_HEIGHT, _WIDTH))
        rays = np.stack(((x - _WIDTH / 2) / _FOCAL, (_HEIGHT / 2 - y) / _FOCAL, -np.ones_like(x)), axis=-1)
        rays /= np.linalg.norm(rays, axis=2, keepdims=True)
        ids, dist = np.empty(x.size, np.int32), np.empty(x.size)
        mj.mj_multiRay(self.model, self.d, _EYE, rays.ravel(), None, 1, -1, ids, dist, x.size, 5)
        xyz = _EYE + rays * dist.reshape(x.shape + (1,))
        self.depth = (_EYE[2] - xyz[..., 2]).astype(np.float32)
        surface = ids.reshape(x.shape)
        rgb = np.full(x.shape + (3,), (199, 210, 220), dtype=np.uint8)
        grid = np.min(np.abs((xyz[..., :2] + 0.025) % 0.05 - 0.025), axis=2) < 0.0005
        rgb[grid] = [174, 189, 201]
        target = surface == self.model.geom("target").id
        local = (xyz[target] - self.d.body("block").xpos) @ self.d.body("block").xmat.reshape(3, 3)
        # A non-repeating printed test pattern anchored on the top of the block.
        u, v = local[:, 0] + 0.043, local[:, 1] + 0.026
        tile = np.random.default_rng(self.seed).integers(0, 4, (20, 20))
        ink = np.array([[23, 68, 110], [23, 109, 150], [255, 213, 120], [235, 243, 238]])
        label = ink[tile[(u / 0.006).astype(int), (v / 0.006).astype(int)]]
        border = (u < 0.005) | (u > 0.081) | (v < 0.005) | (v > 0.047)
        label[border] = [12, 55, 92]
        label[local[:, 2] < 0.0249] = [7, 39, 63]
        rgb[target] = label
        for geom in ("upper", "lower"):
            finger = surface == self.model.geom(geom).id
            rgb[finger] = [48, 62, 78]
            rgb[finger & (abs(xyz[..., 0] - self.d.body("hand").xpos[0]) < 0.015)] = [91, 120, 144]
        return {"cam_head": rgb}

    def get_depths(self) -> dict[str, np.ndarray]:
        return {"cam_head": self.depth}

    def execute_action(self, actions: dict[str, dict[str, Any]]) -> dict[str, str]:
        action = actions["left_arm"]
        key = action["id"]
        if key not in self.elapsed:
            self.origin = self.d.ctrl.copy()
            self.elapsed[key] = 0
        goal = self.origin.copy()
        closing = action["action_type"] == "set_gripper"
        if closing:
            goal[-2:] = 0.055 * action["parameters"]["gripper"]
        else:
            x, _, z = action["parameters"]["pose"][:3]
            goal[:2] = [x + 0.035, z - 0.027]
        for _ in range(40):
            self.elapsed[key] += 1
            u = min(1.0, self.elapsed[key] / (400 if closing else 800))
            self.d.ctrl[:] = self.origin + (goal - self.origin) * (3 * u**2 - 2 * u**3)
            mj.mj_step(self.model, self.d)
        mj.mj_forward(self.model, self.d)
        return {"left_arm": "Motion completed."} if self.elapsed[key] >= (600 if closing else 1000) else {}


async def trial(folder: Path, offset: float, mass: float, seed: int, friction: float) -> dict[str, Any]:
    """Drive the same two commands in every condition, reserving true positions for offline evaluation."""
    folder.mkdir(parents=True)
    driver = Bench(folder, offset, mass, seed, friction)
    sim = start(folder, driver)
    client = RobotClient(folder, "left", "run", "pick")
    pipe = Pipe(folder)
    reviewer = BeforeAfterNode(BeforeAfterNode.Params(body="left", empty_limit=0.02))
    task = asyncio.create_task(reviewer.run(pipe.ctx))
    truth = [driver.d.body("block").xpos.copy()]
    try:
        for i, (kind, params) in enumerate([
            ("set_gripper", {"gripper": 0.0}),
            ("move_ee", {"pose": [0.02, 0, 0.087, 1, 0, 0, 0]}),
        ]):
            action_id = await asyncio.to_thread(execute, sim, client, kind, **params)
            truth.append(driver.d.body("block").xpos.copy())
            await pipe.wait(i + 1)
            assert pipe.sent[i]["data"]["action_id"] == action_id
    finally:
        pipe.finish()
        sim.close()
        await asyncio.wait_for(task, 15)
    (folder / "messages.json").write_text(json.dumps(pipe.sent, indent=2), encoding="utf-8")
    results = [json.loads((pipe.folder(i) / "metrics.json").read_text(encoding="utf-8")) for i in range(2)]
    shift = (truth[2] - truth[1]) * 100
    prediction = results[1]["surface"]["delta_cm"]
    return {
        "case": folder.name, "offset_cm": offset * 100, "mass_g": mass * 1000, "seed": seed, "friction": friction,
        "opening": results[0]["motion"]["opening_after"], "close": results[0]["motion"]["close"],
        "object_xyz_m": np.array(truth).tolist(), "truth_delta_cm": shift.tolist(),
        "truth_lift_cm": float(shift[2]), "truth_distance_cm": float(np.linalg.norm(shift)),
        "surface": results[1]["surface"]["state"], "estimated_delta_cm": prediction,
        "error_cm": None if prediction is None else float(np.linalg.norm(prediction - shift)),
        "artifacts": [str(pipe.folder(i).relative_to(folder).as_posix()) for i in range(2)],
    }


async def experiment(root: Path) -> None:
    """Sweep mass within each initial alignment and retain both measurements and independent ground truth."""
    cv2.ocl.setUseOpenCL(False)
    cv2.setNumThreads(1)
    start_time, cpu = time.perf_counter(), time.process_time()
    rows = []
    for name, y, friction in (("aligned", 0.0, 1.2), ("miss", 0.10, 1.2), ("slip", 0.0, 0.008)):
        for grams in (40, 80, 120, 55, 95, 135):
            seed = 31 if grams % 40 == 0 else grams
            row = await trial(root / f"{name}_{grams}", y, grams / 1000, seed, friction)
            rows.append(row)
            print(row["case"], row["close"], row["surface"], "lift_cm", round(row["truth_lift_cm"], 3),
                  "error_cm", row["error_cm"])
    (root / "summary.json").write_text(json.dumps(rows, indent=2), encoding="utf-8")
    environment = {
        "platform": platform.platform(), "python": platform.python_version(), "mujoco": mj.__version__,
        "numpy": np.__version__, "opencv": cv2.__version__, "opencv_opencl": cv2.ocl.useOpenCL(),
        "camera": "CPU mj_multiRay", "wall_seconds": time.perf_counter() - start_time,
        "process_cpu_seconds": time.process_time() - cpu,
    }
    (root / "environment.json").write_text(json.dumps(environment, indent=2), encoding="utf-8")
    print(environment)
    assert all((r["truth_lift_cm"] > 3) == r["case"].startswith("aligned") for r in rows)
    assert all((r["close"] == "empty_like") == r["case"].startswith("miss") for r in rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    asyncio.run(experiment(parser.parse_args().output.resolve()))
