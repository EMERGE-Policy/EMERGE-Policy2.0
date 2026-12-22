"""Synthetic fixed-camera snapshots for the offline comparison. Run as a script to save a sample PNG."""

from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pytest
from PIL import Image, ImageDraw

# Import just the leaf package. The node registry imports the Linux-only robot file locks.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "emerge" / "nodes"))
from before_after import Snapshot, compare, render
sys.path.pop(0)

BOX = (116, 176, 212, 260)


def sample(folder: Path, tick: int) -> Snapshot:
    """Write the image and depth files a RobotClient observation points at."""
    moved = tick == 105
    x, y = (300, 116) if moved else BOX[:2]
    image = Image.new("RGB", (520, 312), "#293d50")
    draw = ImageDraw.Draw(image)
    for u in range(0, 520, 32):
        draw.line((u, 0, u, 312), fill="#34495d")
    for v in range(0, 312, 32):
        draw.line((0, v, 520, v), fill="#34495d")
    draw.text((14, 12), "SYNTHETIC", fill="#bed1e0")
    draw.rounded_rectangle((x + 6, y + 6, x + 89, y + 77), 8, fill="#e2724e")
    draw.polygon([(x + 30, y + 55), (x + 48, y + 21), (x + 66, y + 55)], fill="#fff4d8")
    draw.rectangle((x + 38, 0, x + 58, y - 24), fill="#8398ac")
    gap = 8 if moved else 35
    draw.rectangle((x - gap, y - 28, x + 96 + gap, y - 12), fill="#cad5df")
    for start in (x - gap, x + 84 + gap):
        draw.rectangle((start, y - 12, start + 12, y + 60), fill="#aebed1")
    path = folder / f"{tick}.jpg"
    image.save(path, quality=95)
    depth = np.full((312, 520), 0.8, dtype=np.float32)
    depth[y + 6:y + 78, x + 6:x + 90] = 0.71
    np.savez(path.with_suffix(".npz"), depth=depth)
    camera = dict(image=str(path), depth=str(path.with_suffix(".npz")), intrinsics=np.eye(3), extrinsics=np.eye(4))
    pose = [0.03, 0.04, 0, 2**-0.5, 0, 0, 2**-0.5] if moved else [0, 0, 0, 1, 0, 0, 0]
    arm = dict(ee_pose=pose, gripper=0.32 if moved else 1.0)
    return Snapshot.read(dict(tick=tick, arms={"left": arm}), dict(tick=tick, cameras={"head": camera}), "left", "head")


def test_pair(tmp_path: Path) -> None:
    a, b = sample(tmp_path, 104), sample(tmp_path, 105)
    original = b.rgb.copy()
    result = compare(a, b, BOX)
    assert result.delta_cm == pytest.approx((3, 4, 0))
    assert result.distance_cm == pytest.approx(5)
    assert result.rotation_deg == pytest.approx(90)
    assert result.shift_px == (184, -60)
    assert result.rgb_changed > 0.7
    assert result.depth_changed == pytest.approx(84 * 72 / (96 * 84))
    assert "100% to 32%" in result.summary
    render(result).save(tmp_path / "comparison.png")
    with Image.open(tmp_path / "comparison.png") as image:
        assert image.size == (1104, 610)
        image.verify()
    np.testing.assert_array_equal(original, b.rgb)


def test_static_and_opposite_quaternion(tmp_path: Path) -> None:
    a = sample(tmp_path, 104)
    result = compare(a, replace(a, tick=105, pose=[0, 0, 0, -1, 0, 0, 0]), BOX)
    assert result.distance_cm == result.rotation_deg == result.rgb_changed == result.depth_changed == 0
    assert result.shift_px == (0, 0)


def test_uncertain_evidence(tmp_path: Path) -> None:
    a = sample(tmp_path, 104)
    b = replace(a, tick=105, depth=None)
    assert compare(a, b, BOX).depth_changed is None
    invalid = np.full(a.rgb.shape[:2], np.nan)
    assert compare(a, replace(b, depth=invalid), BOX).depth_changed is None
    assert compare(a, replace(b, rgb=np.zeros_like(a.rgb)), BOX).shift_px is None
    duplicate = a.rgb.copy()
    duplicate[20:104, 320:416] = a.rgb[176:260, 116:212]
    assert compare(a, replace(b, rgb=duplicate), BOX).shift_px is None
    moved = compare(a, replace(b, extrinsics=np.eye(4) + 0.1), BOX)
    assert moved.shift_px is moved.rgb_changed is moved.depth_changed is None
    assert "View changed" in moved.summary
    render(moved)


def test_command(tmp_path: Path) -> None:
    a, b = sample(tmp_path, 104), sample(tmp_path, 105)
    result = compare(a, b, BOX, target_pose=[0.04, 0.04, 0, 1, 0, 0, 0], target_gripper=0)
    assert "1.00 cm / 90.0 deg" in result.summary
    assert "+32.0 percentage points" in result.summary
    with pytest.raises(ValueError, match="target opening"):
        compare(a, b, BOX, target_gripper=2)


def test_input_errors(tmp_path: Path) -> None:
    a = sample(tmp_path, 104)
    with pytest.raises(ValueError, match="same tick"):
        Snapshot.read({"tick": 1}, {"tick": 2}, "left", "head")
    with pytest.raises(ValueError, match="later tick"):
        compare(a, a, BOX)
    with pytest.raises(ValueError, match="target box"):
        compare(a, replace(a, tick=105), (-1, 0, 20, 20))
    with pytest.raises(ValueError, match="quaternion"):
        compare(a, replace(a, tick=105, pose=[0] * 7), BOX)


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        folder = Path(directory)
        before, after = sample(folder, 104), sample(folder, 105)
        comparison = compare(before, after, BOX, target_pose=[0.031, *after.pose[1:]], target_gripper=0)
        print(comparison.summary)
        render(comparison).save(sys.argv[1])
