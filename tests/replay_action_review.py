"""Replay two scripted actions through the simulation clock, robot files and action review node.

Run `python -m tests.replay_action_review <empty-folder>` from the repository root. Only the driver
and the node's peer are stand-ins. The folder keeps the robot's files, messages.json and each image
where its message's ref points. The scene is synthetic: an offset block moves, then the fingers close
on nothing. Motion alone cannot establish that an object was grasped.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw

from robot import ActionSpec, RobotClient, RobotDriver
from robot.base.protocol.manifest import Manifest
from robot.base.simulation.loop import _Simulation

from emerge.graph.messages import NodeMessage, Peer, Ref
from emerge.nodes.action_review import ActionReviewNode


def _pose(step: int) -> list[float]:
    """Face down the image, move right by 10 cm and roll 30 degrees about the fingers' axis in three ticks."""
    fraction = min(step, 3) / 3
    half = math.radians(15 * fraction)
    w, x = math.cos(half) / math.sqrt(2), math.sin(half) / math.sqrt(2)
    return [-0.05 + 0.10 * fraction, 0, 1, w, x, x, w]


class _Replay(RobotDriver):
    """A fixed camera, an X5 and a block. Depth is missing on the gripper, as on a reflective surface."""

    def start(self) -> None:
        self.step = 0

    def close(self) -> None:
        pass

    def arms(self) -> dict[str, str]:
        return {"left_arm": "ARX X5 arm, synthetic replay"}

    def cameras(self) -> dict[str, str]:
        return {"cam_head": "fixed above the table"}

    def actions(self) -> dict[str, ActionSpec]:
        return {"move_ee": ActionSpec("Move to a pose.", poses=("pose",)),
                "set_gripper": ActionSpec("Set the gripper opening.")}

    def manifest(self) -> Manifest:
        return Manifest.from_json({"bodies": {"left": {"arms": ["left_arm"], "cameras": ["cam_head"]}}})

    def tick_seconds(self) -> float:
        return 0.04

    def get_joint_positions(self, arm: str) -> list[float]:
        return [0.0] * 6

    def get_ee_pose(self, arm: str) -> list[float]:
        return _pose(self.step)

    def get_gripper(self, arm: str) -> float:
        return 1.0 if self.step < 4 else 0.185

    def get_intrinsics(self, camera: str) -> np.ndarray:
        return np.array([[500, 0, 320], [0, 500, 180], [0, 0, 1]])

    def get_extrinsics(self, camera: str) -> np.ndarray:
        return np.eye(4)

    def get_images(self) -> dict[str, np.ndarray]:
        """A 28 by 26 pixel block 32 pixels below the grasp point. Only its surface has moving depth."""
        u = round(320 + 500 * _pose(self.step)[0])
        y, x = np.ogrid[:360, :640]
        light = 13 * np.cos((x - 270) / 170) - y / 18
        table = Image.fromarray((light[:, :, None] + [172, 184, 190]).astype(np.uint8))
        draw = ImageDraw.Draw(table)
        for i in range(20, 640, 30):
            for j in range(15, 360, 30):
                draw.ellipse((i, j, i + 2, j + 2), "#98a4a9")
        draw.rounded_rectangle((u - 14, 199, u + 13, 224), 3, "#be4519")
        draw.rounded_rectangle((u - 13, 199, u + 12, 221), 3, "#fa7132", "#ff9b56")
        draw.line((u - 8, 203, u + 6, 203), "#ffae72", 2)
        self.depth = np.full((360, 640), 1.2, dtype=np.float32)
        self.depth[199:225, u - 14:u + 14] = 0.95

        hand = Image.new("RGBA", table.size)
        pen = ImageDraw.Draw(hand)
        pen.rounded_rectangle((u - 20, -10, u + 20, 116), 8, "#41576b", "#183448", 3)
        pen.rectangle((u - 15, 0, u - 11, 106), "#8198a6")
        pen.rounded_rectangle((u - 42, 97, u + 42, 140), 7, "#263b4d", "#132535", 2)
        pen.rounded_rectangle((u - 36, 106, u + 36, 130), 4, "#536c7d")
        pen.line((u - 12, 118, u + 12, 118), "#4fdbda", 3)
        gap = round(22 * math.cos(math.radians(10 * self.step))) if self.step < 4 else 0
        for sign in (-1, 1):
            center = u + sign * (gap + 6)
            pen.rounded_rectangle((center - 6, 137, center + 6, 187), 3, "#304455", "#172838", 2)
            pen.line((center, 143, center, 168), "#98afbb", 4)
            bolt = u + sign * 27
            pen.ellipse((bolt - 4, 114, bolt + 4, 122), "#a4bfca", "#273b4d")
        table.paste(hand, mask=hand)
        self.depth[np.asarray(hand)[:, :, 3] > 0] = np.nan
        return {"cam_head": np.asarray(table)}

    def get_depths(self) -> dict[str, np.ndarray]:
        return {"cam_head": self.depth}

    def get_score(self) -> float:
        return 0.0

    def is_success(self) -> bool:
        return False

    def get_steps(self) -> int:
        return self.step

    def get_step_limit(self) -> None:
        return None

    def get_end_reason(self) -> None:
        return None

    def execute_action(self, actions: dict[str, dict[str, Any]]) -> dict[str, str]:
        kind = actions["left_arm"]["action_type"]
        assert kind == ("move_ee" if self.step < 3 else "set_gripper")
        self.step += 1
        return {"left_arm": f"Ran {kind}."} if self.step >= 3 else {}

    def save_scene(self, path: Path) -> None:
        path.write_text(str(self.step), encoding="utf-8")

    def load_scene(self, path: Path) -> None:
        self.step = int(path.read_text(encoding="utf-8"))


class _Context:
    """One running peer that ends after receiving the two reviews. It sends the reviewer no messages."""

    run_id = "demo"
    node_id = "review"
    instance_id = "review@v1"

    def __init__(self, session_dir: Path) -> None:
        self.session_dir = session_dir
        self.messages: list[NodeMessage] = []
        self.ready = asyncio.Event()

    def peers(self) -> tuple[Peer, ...]:
        return (Peer(node="operate", type="robot_agent", state="running" if len(self.messages) < 2 else "ended"),)

    def ref_dir(self, ref: Ref) -> Path:
        root = self.session_dir / "runs" / self.run_id / "nodes"
        return root / ref.producer / ref.producer_instance / ref.folder / ref.key

    async def take_messages(self) -> tuple[NodeMessage, ...]:
        return ()

    async def wait_for_run_permission(self) -> bool:
        return True

    async def wait_for_message(self, timeout: float) -> bool:
        self.ready.set()
        await asyncio.sleep(timeout)
        return False

    async def send_message(
        self, to: str, *, text: str | None = None, data: Mapping[str, Any] | None = None, refs: Iterable[Ref] = ()
    ) -> NodeMessage:
        assert to == "operate"
        seq = len(self.messages) + 1
        message = NodeMessage(sender=self.node_id, seq=seq, content_time=seq, timestamp=time.time(),
                              text=text, data=data, refs=tuple(refs))
        self.messages.append(message)
        return message


async def replay(folder: Path) -> None:
    """Let the reviewer read both finished actions after the second one has already replaced the first."""
    folder.mkdir(parents=True, exist_ok=True)
    if any(folder.iterdir()):
        raise SystemExit(f"choose an empty folder, {folder} is not empty")
    ctx = _Context(folder)
    node = ActionReviewNode(ActionReviewNode.Params(body="left"))
    driver = _Replay()
    driver.start()
    clock = _Simulation(driver, folder, poll_interval=0.01, jpeg_quality=95, save_scene=False, record=False)
    try:
        client = RobotClient(folder, "left", run=ctx.run_id, node="operate")
        target = _pose(3)
        target[0] += 0.01
        sent = []
        async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
            review = tasks.create_task(node.run(ctx))
            await ctx.ready.wait()
            for kind, params, ticks in (("move_ee", {"pose": target}, 3), ("set_gripper", {"gripper": 0}, 1)):
                if not clock.writer.quiet.wait(5):
                    raise TimeoutError("snapshot writer stalled")
                ids = client.send_action({"left_arm": {"action_type": kind, "parameters": params}})
                sent.append(ids["left_arm"])
                for _ in range(ticks):
                    if not clock._step():
                        raise RuntimeError(f"the simulation did not advance for {kind!r}")
        assert review.result().name == "done"
    finally:
        clock.close()
        driver.close()

    first, second = ctx.messages
    assert [m.data["action_id"] for m in ctx.messages] == sent
    assert [(m.data["before_tick"], m.data["after_tick"]) for m in ctx.messages] == [(0, 3), (3, 4)]
    motion = first.data["motion"]
    assert math.isclose(motion["distance_cm"], 10) and math.isclose(motion["rotation_deg"], 30)
    assert math.isclose(motion["position_error_cm"], 1) and abs(motion["orientation_error_deg"]) < 1e-8
    assert "Foreground ~(+50," in first.data["vision"]
    assert second.data["motion"]["contact"] == "consistent with empty closure"
    for message in ctx.messages:
        image = ctx.ref_dir(message.refs[0]) / "comparison.png"
        assert image.is_file()
        print(message.text, image.relative_to(folder), sep="\n")
    records = [{"to": "operate", **m.model_dump(mode="json")} for m in ctx.messages]
    (folder / "messages.json").write_text(json.dumps(records, indent=2, allow_nan=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    asyncio.run(replay(parser.parse_args().folder.resolve()))
