"""Render a deterministic synthetic example for the grasp_preview supplied-pose mode.

Run from the repository root:

    python -m tests.demo_grasp_pose_preview /tmp/grasp-pose-preview-demo

The same 480x320 wrist-camera RGB-D frame is checked with two depth readings: clear space behind the open gripper,
and a surface in front of it on the approach path. The open-gripper mesh, camera projection, collision check and
text are the node's own; only the scene and the two-finger mesh are synthetic. No SAM3 or GraspNet call is made.
"""

from __future__ import annotations

import argparse
import tempfile
from pathlib import Path

import numpy as np
import trimesh
from PIL import Image, ImageDraw, ImageFont

from emerge.nodes.grasp_preview.gripper import Gripper
from emerge.nodes.grasp_preview.node import GraspPreviewNode, _pose_preview
from robot.base.protocol.frames import matrix_pose

WIDTH, HEIGHT = 480, 320
FX = FY = 420.0
CENTER = (240.0, 160.0)
INTRINSICS = np.array([[FX, 0.0, CENTER[0]], [0.0, FY, CENTER[1]], [0.0, 0.0, 1.0]])
_BG = (19, 24, 29)
_TEXT = (238, 244, 244)
_MUTED = (169, 190, 194)
_GREEN = (134, 239, 172)
_ORANGE = (253, 164, 96)


def _finger_parts(directory: Path) -> list[dict[str, object]]:
    paths = []
    for index in range(2):
        box = trimesh.creation.box(extents=(0.06, 0.01, 0.02))
        box.apply_translation((0.03, 0.0, 0.0))
        path = directory / f"finger_{index}.stl"
        box.export(path)
        paths.append(path)
    return [
        {"mesh": str(paths[0]), "pose": [0.0, 0.025, 0.0, 1.0, 0.0, 0.0, 0.0],
         "opening": [0.0, 0.02, 0.0]},
        {"mesh": str(paths[1]), "pose": [0.0, -0.025, 0.0, 1.0, 0.0, 0.0, 0.0],
         "opening": [0.0, -0.02, 0.0]},
    ]


def _scene() -> tuple[np.ndarray, np.ndarray]:
    image = Image.new("RGB", (WIDTH, HEIGHT), (34, 48, 58))
    draw = ImageDraw.Draw(image)
    for row in range(HEIGHT):
        fraction = row / HEIGHT
        colour = (int(32 + 20 * fraction), int(47 + 27 * fraction), int(58 + 30 * fraction))
        draw.line((0, row, WIDTH, row), fill=colour)
    draw.rounded_rectangle((35, 50, 445, 285), radius=22, fill=(42, 82, 88), outline=(94, 156, 154), width=3)
    for column in range(55, 440, 38):
        draw.line((column, 60, column, 275), fill=(53, 99, 105), width=2)
    for row in range(70, 280, 38):
        draw.line((45, row, 435, row), fill=(53, 99, 105), width=2)
    draw.ellipse((62, 78, 112, 128), fill=(40, 119, 155), outline=(150, 220, 235), width=3)
    draw.rectangle((378, 190, 420, 246), fill=(146, 112, 58), outline=(243, 194, 93), width=3)
    draw.rounded_rectangle((268, 132, 332, 210), radius=12, fill=(191, 68, 55), outline=(255, 175, 125), width=4)
    draw.ellipse((278, 125, 322, 151), fill=(80, 28, 30), outline=(255, 201, 149), width=3)
    draw.rectangle((286, 153, 316, 163), fill=(248, 208, 125))
    rng = np.random.default_rng(1)
    pixels = np.asarray(image).astype(np.int16) + rng.integers(-3, 4, (HEIGHT, WIDTH, 1))
    rgb = np.clip(pixels, 0, 255).astype(np.uint8)
    rows, columns = np.indices((HEIGHT, WIDTH))
    depth = (1.05 + 0.00008 * (columns - 240) + 0.00004 * (rows - 160)).astype(np.float32)
    depth[(columns >= 268) & (columns < 332) & (rows >= 132) & (rows < 210)] = 0.68
    return rgb, depth


def _candidate_pose() -> list[float]:
    origin = np.array([-0.012, 0.0, 0.5])
    target = np.array([(300 - CENTER[0]) * 0.68 / FX, (170 - CENTER[1]) * 0.68 / FY, 0.68])
    forward = target - origin
    forward /= np.linalg.norm(forward)
    up = np.array([0.0, -1.0, 0.0])
    left = np.cross(up, forward)
    left /= np.linalg.norm(left)
    up = np.cross(forward, left)
    up /= np.linalg.norm(up)
    matrix = np.eye(4)
    matrix[:3, :3] = np.column_stack((forward, left, up))
    matrix[:3, 3] = origin
    return list(matrix_pose(matrix))


def _cloud(depth: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    rows, columns = np.indices(depth.shape)
    x = (columns - CENTER[0]) * depth / FX
    y = (rows - CENTER[1]) * depth / FY
    return np.stack((x, y, depth), axis=-1), np.isfinite(depth) & (depth > 0)


def make_demo(output: Path) -> tuple[str, str]:
    output.mkdir(parents=True, exist_ok=True)
    rgb, clear_depth = _scene()
    request = GraspPreviewNode.Request(
        body="left", arm="left_arm", image="synthetic wrist RGB-D", pose=_candidate_pose()
    )
    with tempfile.TemporaryDirectory() as directory:
        gripper = Gripper(_finger_parts(Path(directory)), 1.0)
        results = {}
        for name, depth in (("clear", clear_depth), ("blocked", clear_depth.copy())):
            if name == "blocked":
                rows, columns = np.indices(depth.shape)
                depth[(columns > 200) & (columns < 310) & (rows > 130) & (rows < 190)] = 0.53
            cloud, measured = _cloud(depth)
            text, image = _pose_preview(
                request,
                "Pose preview of synthetic wrist RGB-D for arm left_arm of body left",
                rgb,
                depth,
                cloud,
                measured,
                INTRINSICS,
                np.eye(4),
                gripper,
            )
            results[name] = (text, image)
            image.save(output / f"{name}.png")
            (output / f"{name}.txt").write_text(text + "\n", encoding="utf-8")
        _compose(results, output / "grasp-pose-preview-demo.png")
    return results["clear"][0], results["blocked"][0]


def _compose(results: dict[str, tuple[str, Image.Image]], output: Path) -> None:
    margin, gap, top, bottom = 18, 14, 68, 54
    width = margin * 2 + WIDTH * 2 + gap
    height = top + HEIGHT + bottom
    canvas = Image.new("RGB", (width, height), _BG)
    draw = ImageDraw.Draw(canvas)
    title = ImageFont.load_default(size=24)
    label = ImageFont.load_default(size=18)
    small = ImageFont.load_default(size=14)
    draw.text((margin, 14), "GRASP PREVIEW · supplied end-effector pose", fill=_TEXT, font=title)
    for index, name in enumerate(("clear", "blocked")):
        x = margin + index * (WIDTH + gap)
        text, image = results[name]
        canvas.paste(image, (x, top))
        hits = text.split("Depth check: ", 1)[1].split(" sampled", 1)[0]
        if name == "clear":
            caption = f"CLEAR · {hits} depth hits · no collision seen"
            colour = _GREEN
        else:
            caption = f"BLOCKED · {hits} depth hits · would run into the depth"
            colour = _ORANGE
        draw.text((x, top - 28), caption, fill=colour, font=label)
    footer = (
        "Synthetic 480x320 wrist RGB-D, real node geometry: blue ghost = open gripper, yellow arrow = 8 cm approach "
        "from pregrasp.\nNo SAM3/GraspNet call in this mode; only what this camera's depth sees is checked."
    )
    draw.text((margin, height - 42), footer, fill=_MUTED, font=small, spacing=2)
    canvas.save(output)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", nargs="?", default="grasp-pose-preview-demo", type=Path)
    arguments = parser.parse_args()
    clear, blocked = make_demo(arguments.output)
    print(clear)
    print()
    print(blocked)
    print(f"wrote {arguments.output / 'grasp-pose-preview-demo.png'}")


if __name__ == "__main__":
    main()
