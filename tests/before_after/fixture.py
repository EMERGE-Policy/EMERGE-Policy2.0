"""A scripted driver for EMERGE's simulation loop and an in-memory peer for its real node context.

The driver can leave an action running across several ticks. The message pipe is local to the test:
it acknowledges each SEND just as the runtime would, without a provider or a model.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import numpy as np

from emerge.graph.messages import NodeMessage, Peer, Ref
from emerge.nodes.before_after import BeforeAfterNode
from emerge.runtime.bus import Kind
from emerge.runtime.context import RuntimeNodeContext
from emerge.runtime.process import NodeLaunch
from robot import ActionSpec, RobotClient, RobotDriver
from robot.base.protocol.manifest import Manifest
from robot.base.simulation.loop import _Simulation


class ScriptedDriver(RobotDriver):
    """Two bodies, independent action durations. Each arm moves once on its final tick."""

    def __init__(self) -> None:
        self.elapsed: dict[str, int] = {}
        self.x = dict.fromkeys(self.arms(), 0.0)
        self.opening = 1.0

    def arms(self) -> dict[str, str]:
        return {"left_arm": "Scripted arm", "right_arm": "Other arm"}

    def cameras(self) -> dict[str, str]:
        return {}

    def actions(self) -> dict[str, ActionSpec]:
        return {"move_ee": ActionSpec("Goal in body coordinates", poses=("pose",)),
                "set_gripper": ActionSpec("Finger command"), "stay": ActionSpec("Wait a few ticks")}

    def manifest(self) -> Manifest:
        return Manifest.from_json({"bodies": {
            name: {"arms": [name + "_arm"], "cameras": list(self.cameras())} for name in ("left", "right")
        }})

    def tick_seconds(self) -> float:
        return 0.04

    def get_joint_positions(self, arm: str) -> list[float]:
        return [0.0] * 6

    def get_ee_pose(self, arm: str) -> list[float]:
        return [self.x[arm], 0.0, 0.8, 1.0, 0.0, 0.0, 0.0]

    def get_gripper(self, arm: str) -> float:
        return self.opening

    def get_images(self) -> dict[str, np.ndarray]:
        return {}

    def get_intrinsics(self, camera: str) -> np.ndarray:
        return np.eye(3)

    def get_extrinsics(self, camera: str) -> np.ndarray:
        return np.eye(4)

    def get_score(self) -> float:
        return 0.0

    def is_success(self) -> bool:
        return False

    def get_steps(self) -> int:
        return sum(self.elapsed.values())

    def get_step_limit(self) -> int | None:
        return None

    def get_end_reason(self) -> None:
        return None

    def execute_action(self, actions: dict[str, dict[str, Any]]) -> dict[str, str]:
        results = {}
        for arm, action in actions.items():
            key, parameters = action["id"], action["parameters"]
            self.elapsed[key] = self.elapsed.get(key, 0) + 1
            if self.elapsed[key] < parameters.get("steps", 1):
                continue
            if parameters.get("reject"):
                results[arm] = "Failed: target out of reach."
            else:
                if "pose" in parameters:
                    self.x[arm] = parameters["pose"][0]
                results[arm] = "Completed."
        return results

    def save_scene(self, path: Path) -> None:
        raise AssertionError("scene saving disabled")

    def load_scene(self, path: Path) -> None:
        raise AssertionError("no initial scene")

    def start(self) -> None:
        pass

    def close(self) -> None:
        pass


def start(folder: Path, driver: RobotDriver) -> _Simulation:
    """Run the real writer, keeping clock advancement deterministic for assertions."""
    folder.mkdir(parents=True, exist_ok=True)
    driver.start()
    simulation = _Simulation(driver, folder.resolve(), 0.01, 95, False, False)
    if not simulation.writer.quiet.wait(15):
        raise TimeoutError("initial snapshot")
    return simulation


def execute(simulation: _Simulation, client: RobotClient, kind: str, **parameters: Any) -> str:
    """Send through the standard arm API, stepping until publication or timeout."""
    arm = client.body + "_arm"
    key = client.send_action({arm: {"action_type": kind, "parameters": parameters}})[arm]
    for _ in range(100):
        if not simulation._step() or not simulation.writer.quiet.wait(15):
            raise RuntimeError("action did not advance")
        if client.read_action(arm)["status"] in ("completed", "failed"):
            return key
    raise TimeoutError(key)


class Pipe:
    """In-process transport with real request, peer, ref, pause and reply serialization."""

    def __init__(self, folder: Path, peers: tuple[str, ...] = ("pick",), paused: bool = False) -> None:
        self.sent: list[dict[str, Any]] = []
        self.arrived = asyncio.Event()
        launch = NodeLaunch(
            run_id="run", node_id="review", instance_id="review@v1", node_type="before_after", locator={},
            params={"body": "left"}, description="Inspect actions", workspace=str(folder), session_dir=str(folder),
            peers=[Peer(node=name, type="robot_agent", state="running").model_dump() for name in peers],
            config={"model": {"name": "unused", "api_mode": "responses", "provider": "openai",
                              "limit": {"context": 100000, "output": 20000}}}, paused=paused,
        )
        self.ctx = RuntimeNodeContext(launch, self.receive)
        self.ctx.bind(BeforeAfterNode)

    def receive(self, outgoing: dict[str, Any]) -> None:
        assert outgoing["kind"] == Kind.SEND
        self.sent.append(outgoing)
        seq = len(self.sent)
        message = NodeMessage(sender="review", seq=seq, timestamp=0, content_time=seq, text=outgoing["text"],
                              data=outgoing["data"], refs=outgoing["refs"])
        self.ctx.receive({"kind": Kind.REPLY, "req": outgoing["req"], "ok": True,
                          "result": message.model_dump(mode="json")})
        self.arrived.set()

    async def wait(self, count: int) -> None:
        while len(self.sent) < count:
            self.arrived.clear()
            await asyncio.wait_for(self.arrived.wait(), 20)

    def folder(self, index: int) -> Path:
        return self.ctx.ref_dir(Ref.model_validate(self.sent[index]["refs"][0]))

    def finish(self) -> None:
        self.ctx.receive({"kind": Kind.PEERS, "peers": []})
