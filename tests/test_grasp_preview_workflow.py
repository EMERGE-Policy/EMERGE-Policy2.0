"""Run the real robot agent's read-only grasp feedback loop on a procedural RGB-D scene."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import tempfile
import unittest
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import numpy as np
from PIL import Image

from emerge.config import AgentConfig
from emerge.models.types import Message, ModelRequest, ModelResponse, StreamDone, TextPart, ToolCall
from emerge.nodes.robot_agent.agent import RobotAgent
from robot.base.protocol.actions import ActionFile, Arm, Holder
from robot.base.protocol.fileio import write_json
from robot.base.protocol.paths import action_path, body_path, depth_path, image_path
from robot.base.protocol.snapshots import Camera, Observation, Snapshot, State, publish


# A 480x320 calibrated overhead camera with optical z pointing down in the body's frame.
_INTRINSICS = [[400, 24, 240], [0, 400, 160], [0, 0, 1]]
_EXTRINSICS = [[1, 0, 0, 0], [0, -1, 0, 0], [0, 0, -1, 1.2], [0, 0, 0, 1]]
_PIXEL = [240, 152]
# The initial pose projects to the selected pixel but is behind the blue cuboid's surface.
_ORIENTATION = [math.sqrt(3) / 2, 0, 0.5, 0]
_INITIAL_POSE = [0.0012, 0.02, 0.2, *_ORIENTATION]


def render_scene() -> tuple[np.ndarray, np.ndarray]:
    """A synthetic table and two cuboids; colour and optical depth come from the same pinhole rays."""
    rows, columns = np.indices((320, 480))
    rays = np.stack((columns, rows, np.ones_like(rows)), axis=-1) @ np.linalg.inv(_INTRINSICS).T
    depth = np.full(rows.shape, 1.2, dtype=float)
    checker = ((rows // 32 + columns // 32) % 2) * 8
    rgb = np.stack([channel + checker for channel in (176, 168, 154)], axis=-1).astype(float)
    # Bounds are in the camera frame, with the table plane at z = 1.2 m.
    boxes = [
        ([-0.06, -0.065, 0.82], [0.06, 0.045, 1.2], [67, 128, 185]),
        ([0.14, 0.04, 0.96], [0.26, 0.15, 1.2], [202, 122, 65]),
    ]
    for lower, upper, color in boxes:
        with np.errstate(divide="ignore"):
            first, last = np.asarray(lower) / rays, np.asarray(upper) / rays
        entry = np.minimum(first, last)
        near = entry.max(axis=-1)
        far = np.maximum(first, last).min(axis=-1)
        hit = (near > 0) & (near <= far) & (near < depth)
        shade = np.array([0.70, 0.84, 1.0])[entry.argmax(axis=-1)]
        depth[hit] = near[hit]
        rgb[hit] = shade[hit, None] * np.asarray(color)
    return rgb.astype(np.uint8), depth.astype(np.float32)


class _ScriptedModel:
    """A deterministic feedback policy; each correction consumes a real preceding tool response."""

    def __init__(self) -> None:
        self.step = 0
        self.image = ""
        self.reports: list[dict[str, Any]] = []
        self.calls: list[str] = []
        self.corrected_pose: list[float] = []

    async def stream(self, request: ModelRequest) -> AsyncIterator[StreamDone]:
        """Exercise the real stream consumer and its tool messages without a provider or API key."""
        step = self.step
        self.step += 1
        if step:
            last = request.messages[-1]
            assert last.role == "tool" and last.tool_call_id == f"preview-{step - 1}"
        if step == 0:
            assert any(spec.name == "grasp_preview" for spec in request.tools)
            name, arguments = "read_observation", {"body": "left"}
        elif step == 1:
            self.image = json.loads(last.text)["cameras"]["head"]["image"]
            name, arguments = "grasp_preview", {
                "body": "left", "image": self.image, "pose": _INITIAL_POSE,
            }
        elif step in (2, 4):
            report = json.loads(last.text)
            self.reports.append(report)
            assert [part.path for part in last.images] == [report["preview_image"]]
            center = report["center"]
            np.testing.assert_allclose(center["pixel"], _PIXEL, rtol=0, atol=1e-8)
            assert report["segments"]
            if step == 2:
                assert center["visibility"] == "occluded" and center["depth_delta"] > 0.17
                name, arguments = "locate_pixels", {
                    "body": "left", "image": self.image, "pixels": [center["pixel"]],
                }
            else:
                assert center["visibility"] == "visible" and abs(center["depth_delta"]) < 1e-7
                name, arguments = "finish", {
                    "outcome": "success", "reason": "The revised centre projects to the measured surface.",
                }
        elif step == 3:
            point = json.loads(last.text)["points"][0]["point"]
            np.testing.assert_allclose(point, [0.000984, 0.0164, 0.38], rtol=0, atol=1e-7)
            self.corrected_pose = [*point, *_ORIENTATION]
            name, arguments = "grasp_preview", {
                "body": "left", "image": self.image, "pose": self.corrected_pose,
            }
        elif step == 5:
            assert "recorded outcome 'success'" in last.text
            response = ModelResponse(message=Message(role="assistant", content=[TextPart(text="Preview checked.")]))
            yield StreamDone(response=response)
            return
        else:
            raise AssertionError(f"unexpected model request {step}")
        self.calls.append(name)
        message = Message(role="assistant", tool_calls=[ToolCall(id=f"preview-{step}", name=name, arguments=arguments)])
        yield StreamDone(response=ModelResponse(message=message, finish_reason="tool_calls"))


async def run_preview_workflow(root: Path) -> dict[str, Any]:
    """Publish the scene, run the agent and preserve its actual preview PNGs and JSON trajectory."""
    root = root.resolve()
    body = root / "robot" / "left"
    write_json(body_path(body), {"base_pose": None, "arms": {"arm": "one arm"},
                                "cameras": {"head": "overhead camera"}, "actions": {}})
    action = action_path(body)
    write_json(action, ActionFile({"arm": Arm(holder=Holder(run="run", node="another"))}).to_json())
    image, depth_file = image_path(body, 1, "head"), depth_path(body, 1, "head")
    image.parent.mkdir(parents=True)
    rgb, depth = render_scene()
    np.testing.assert_allclose(depth[152, 240], 0.82, rtol=0, atol=1e-7)
    Image.fromarray(rgb).save(image, quality=95)
    np.savez_compressed(depth_file, depth=depth)
    camera = Camera(image.relative_to(root).as_posix(), depth_file.relative_to(root).as_posix(),
                    _INTRINSICS, _EXTRINSICS)
    publish(body, Snapshot(State(1, {}), Observation(1, {"head": camera})))
    original = {path: path.read_bytes() for path in (image, depth_file, action)}

    model = _ScriptedModel()
    node = SimpleNamespace(session_dir=root, node_id="grasp_workflow", run_id="run",
                           artifacts_dir=root / "artifacts", outcomes=("success", "failure"),
                           config=SimpleNamespace(memory_md=root / "memory" / "MEMORY.md", agent=AgentConfig()),
                           get_model_client=lambda: model, emitter=None,
                           wait_for_run_permission=AsyncMock(return_value=True),
                           take_main_agent_messages=AsyncMock(return_value=[]))
    agent = RobotAgent(node)
    outcome = await asyncio.wait_for(agent.run("Check and revise the proposed grasp without moving."), timeout=10)
    assert outcome.name == "success"
    assert model.calls == ["read_observation", "grasp_preview", "locate_pixels", "grasp_preview", "finish"]
    assert all(path.read_bytes() == contents for path, contents in original.items())
    before, after = model.reports
    assert before["preview_image"] != after["preview_image"]
    for report in model.reports:
        with Image.open(root / report["preview_image"]) as preview:
            assert preview.format == "PNG" and preview.width == 480
            preview.load()
    trajectory = {
        "scene": "procedural synthetic RGB-D; not a real-camera capture",
        "policy": "scripted model; actual RobotAgent loop and tools",
        "image": image.relative_to(root).as_posix(),
        "depth": depth_file.relative_to(root).as_posix(),
        "tool_order": model.calls,
        "initial_pose": _INITIAL_POSE,
        "corrected_pose": model.corrected_pose,
        "initial_preview": before,
        "corrected_preview": after,
        "source_rgb_depth_action_unchanged": True,
        "outcome": outcome.model_dump(),
    }
    write_json(root / "workflow.json", trajectory)
    return trajectory


class GraspPreviewWorkflowTest(unittest.TestCase):
    def test_preview_feedback(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            result = asyncio.run(run_preview_workflow(Path(temp)))
            self.assertEqual(result["initial_preview"]["center"]["visibility"], "occluded")
            self.assertEqual(result["corrected_preview"]["center"]["visibility"], "visible")
            self.assertTrue(result["source_rgb_depth_action_unchanged"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="New directory for reproducible evidence.")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    print(json.dumps(asyncio.run(run_preview_workflow(args.output)), indent=2, allow_nan=False))
