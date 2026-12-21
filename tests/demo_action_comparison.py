"""Render a deterministic, controlled RGB-D example for the action_comparison node.

Run from the repository root:

    python -m tests.demo_action_comparison /tmp/action-comparison-demo

It is a synthetic replay, not a RoboDojo capture: a fixed camera sees a textured block slide 8.5 cm to the right
while the arm state moves and closes its gripper on nothing. The script runs the same compare, describe, data and
draw functions as the node and writes comparison.png, summary.txt and measurements.json into the output folder.
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw

from emerge.nodes.action_comparison.compare import (
    compare_snapshots,
    comparison_data,
    describe,
)
from emerge.nodes.action_comparison.draw import draw_comparison

WIDTH, HEIGHT = 400, 260
DEPTH = 0.8
FLOW_SHIFT_PIXELS = 32
FOCAL = 300.0
CENTER = (200.0, 130.0)
INTRINSICS = [[FOCAL, 0.0, CENTER[0]], [0.0, FOCAL, CENTER[1]], [0.0, 0.0, 1.0]]


def _pose_from_pixel(column: float, row: float, z: float, turn_deg: float) -> list[float]:
    half = math.radians(turn_deg) / 2
    return [
        (column - CENTER[0]) * z / FOCAL,
        (row - CENTER[1]) * z / FOCAL,
        z,
        math.cos(half),
        0.0,
        0.0,
        math.sin(half),
    ]


def _rgb(block_x: int) -> np.ndarray:
    image = Image.new("RGB", (WIDTH, HEIGHT), (35, 55, 68))
    draw = ImageDraw.Draw(image)
    # A simple mat, grid and a few static marks give optical flow something to follow without changing the state.
    draw.rounded_rectangle((24, 38, 376, 232), radius=18, fill=(45, 76, 86), outline=(75, 114, 124), width=2)
    for x in range(40, 370, 32):
        draw.line((x, 44, x, 226), fill=(52, 86, 96), width=1)
    for y in range(52, 226, 32):
        draw.line((30, y, 370, y), fill=(52, 86, 96), width=1)
    draw.ellipse((52, 58, 88, 94), fill=(50, 128, 161), outline=(150, 221, 235), width=3)
    draw.rectangle((324, 168, 352, 208), fill=(136, 108, 69), outline=(235, 190, 95), width=3)
    # The tracked block: a bright body with a few internal marks for a textured surface.
    left, top, right, bottom = block_x, 112, block_x + 64, 172
    draw.rounded_rectangle((left, top, right, bottom), radius=7, fill=(218, 84, 64), outline=(255, 194, 145), width=3)
    draw.rectangle((left + 8, top + 10, left + 26, top + 23), fill=(255, 220, 140))
    draw.rectangle((left + 36, top + 34, right - 9, top + 46), fill=(52, 158, 187))
    draw.ellipse((left + 30, top + 13, left + 43, top + 26), fill=(250, 162, 96))
    rng = np.random.default_rng(42)
    pixel_noise = rng.integers(-3, 4, (HEIGHT, WIDTH, 1))
    return np.clip(np.asarray(image).astype(np.int16) + pixel_noise, 0, 255).astype(np.uint8)


def _depth(block_x: int) -> np.ndarray:
    depth = np.ones((HEIGHT, WIDTH), dtype=np.float32)
    depth[112:172, block_x:block_x + 64] = DEPTH
    return depth


def _camera(image_path: Path, depth_path: Path) -> dict[str, Any]:
    return {
        "image": str(image_path),
        "depth": str(depth_path),
        "intrinsics": INTRINSICS,
        "extrinsics": np.eye(4).tolist(),
    }


def make_demo(output: Path) -> str:
    output.mkdir(parents=True, exist_ok=True)
    frames = output / "frames"
    frames.mkdir(exist_ok=True)
    before_x, after_x = 208, 208 + FLOW_SHIFT_PIXELS
    before_camera = {}
    after_camera = {}
    for name, block_x, target in (("before", before_x, before_camera), ("after", after_x, after_camera)):
        rgb_path, depth_path = frames / f"{name}.jpg", frames / f"{name}.npz"
        Image.fromarray(_rgb(block_x)).save(rgb_path, quality=95)
        np.savez_compressed(depth_path, depth=_depth(block_x))
        target.update(_camera(rgb_path, depth_path))
    before_pose = _pose_from_pixel(230, 110, DEPTH, 0.0)
    after_pose = _pose_from_pixel(272, 140, DEPTH, 15.0)
    before_state = {
        "tick": 0,
        "arms": {"left_arm": {"joint_positions": [0.0] * 6, "ee_pose": before_pose, "gripper": 1.0}},
    }
    after_state = {
        "tick": 7,
        "arms": {"left_arm": {"joint_positions": [0.1, -0.2, 0.3, 0.0, 0.0, 0.0],
                               "ee_pose": after_pose, "gripper": 0.19}},
    }
    before_observation = {"tick": 0, "cameras": {"cam_head": before_camera}, "extra": {}}
    after_observation = {"tick": 7, "cameras": {"cam_head": after_camera}, "extra": {}}
    record = {
        "id": "a7c9e1b2f304",
        "run": "demo-run",
        "node": "robot_left",
        "arm": "left_arm",
        "action_type": "move_ee",
        "parameters": {"pose": after_pose, "gripper": 0.0},
        "status": "completed",
        "result": "Ran move_ee on left_arm.",
        "before_tick": 0,
        "after_tick": 7,
    }
    body_record = {
        "cameras": {
            "cam_head": "fixed, above and behind the table",
            "cam_wrist": "on the wrist of left_arm",
        }
    }
    comparison = compare_snapshots(
        "left",
        [record],
        before_state,
        after_state,
        before_observation,
        after_observation,
        body_record,
    )
    summary = describe(comparison)
    image = draw_comparison(comparison, before_observation, after_observation, summary)
    image.save(output / "comparison.png")
    (output / "summary.txt").write_text(summary + "\n", encoding="utf-8")
    (output / "measurements.json").write_text(
        json.dumps(comparison_data(comparison), indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", nargs="?", default="action-comparison-demo", type=Path)
    arguments = parser.parse_args()
    print(make_demo(arguments.output))
    print(f"wrote {arguments.output / 'comparison.png'}")


if __name__ == "__main__":
    main()
