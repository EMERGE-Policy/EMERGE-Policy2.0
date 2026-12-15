"""Reproduce the grasp preview checks with generated RGB-D snapshots on a CPU.

Run from the repository root after installing the project. Give a directory outside the checkout for the
generated conversation and results.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
from collections.abc import AsyncIterator
from pathlib import Path
from shutil import copyfile
from tempfile import mkdtemp
from types import SimpleNamespace
from unittest import TestCase

import numpy as np
from PIL import Image
from robot import RobotClient, RobotError
from robot.base.protocol.fileio import write_json
from robot.base.protocol.paths import body_dir, body_path, depth_path, image_path, robot_dir
from robot.base.protocol.snapshots import Camera, Observation, Snapshot, State, publish

from emerge.agent.state import TurnContext
from emerge.callbacks import CallbackManager, CallbackView
from emerge.config import AgentConfig
from emerge.graph.messages import NodeMessage, Peer
from emerge.models.client import ModelClient
from emerge.models.types import Message, ModelRequest, ModelResponse, StreamDone, TextPart, ToolCall
from emerge.nodes.deps import NodeAgentDeps
from emerge.nodes.robot_agent.node import RobotAgentNode
from emerge.nodes.robot_agent.tools.grasp_preview import (
    _project_gripper,
    _sample_labels,
    _sample_segment,
    grasp_preview,
)
from emerge.runtime.transcript import NodeLog
from emerge.tools_library.images import Annotation, Panel, image_process


def publish_camera(
    session_dir: Path,
    body: str,
    tick: int,
    focal: float,
    camera_x: float,
    depth: float | np.ndarray | None,
    size: tuple[int, int] = (100, 100),
) -> Path:
    """Publish an image of `size` `(width, height)` with a known camera and the given depth, or no depth."""
    width, height = size
    folder = body_dir(robot_dir(session_dir), body)
    image = image_path(folder, tick, "cam_head")
    image.parent.mkdir(parents=True, exist_ok=True)
    rgb = np.full((height, width, 3), [51, 65, 85], dtype=np.uint8)
    depth_file = None
    if depth is not None:
        plane = np.broadcast_to(np.asarray(depth, dtype=np.float32), (height, width))
        rgb[plane < 0.9] = [139, 118, 172]
        rgb[~np.isfinite(plane)] = [65, 74, 87]
        depth_file = depth_path(folder, tick, "cam_head")
        np.savez_compressed(depth_file, depth=plane)
    Image.fromarray(rgb).save(image)
    extrinsics = np.eye(4)
    extrinsics[0, 3] = camera_x
    camera = Camera(
        image.relative_to(session_dir).as_posix(),
        depth_file.relative_to(session_dir).as_posix() if depth_file is not None else None,
        [[focal, 0, width / 2], [0, focal, height / 2], [0, 0, 1]],
        extrinsics.tolist(),
    )
    publish(folder, Snapshot(State(tick, {}), Observation(tick, {"cam_head": camera})))
    return image


def check_locate_pixels(session_dir: Path) -> tuple[Path, Path, Path]:
    """Keep both known answers and the original point-location errors after a newer tick is published."""
    for body in ("left", "right"):
        write_json(body_path(body_dir(robot_dir(session_dir), body)), {
            "base_pose": None, "arms": {}, "cameras": {"cam_head": "head camera"}, "actions": {}, "grippers": {},
        })
    old_image = publish_camera(session_dir, "left", 10, 100, 0.10, 1.00)
    new_image = publish_camera(session_dir, "left", 11, 140, 0.20, 1.40)
    other_body = publish_camera(session_dir, "right", 10, 100, 0.10, 1.00)
    client = RobotClient(session_dir, "left")
    assert client.read_observation()["tick"] == 11
    for image, expected in ((old_image, [0.30, 0.00, 1.00]), (new_image, [0.40, 0.00, 1.40])):
        located = client.locate_pixels(image, [[70, 50]])
        assert located["camera"] == "cam_head"
        point, = located["points"]
        assert set(point) == {"pixel", "point", "depth", "depth_around"}
        assert point["pixel"] == [70, 50]
        np.testing.assert_allclose(point["point"], expected, atol=1e-6)
        np.testing.assert_allclose(point["depth_around"], [expected[2], expected[2]], atol=1e-6)
        np.testing.assert_allclose(point["depth"], expected[2], atol=1e-6)
    with TestCase().assertRaisesRegex(RobotError, "is not a camera image of body 'left'"):
        client.locate_pixels(other_body, [[70, 50]])
    no_depth = publish_camera(session_dir, "left", 12, 100, 0.10, None)
    with TestCase().assertRaisesRegex(RobotError, "camera 'cam_head' measures no depth"):
        client.locate_pixels(no_depth, [[70, 50]])
    print("PASS locate_pixels: two known points, foreign body, and RGB-only camera")
    return old_image, no_depth, other_body


def check_read_camera(session_dir: Path, old_image: Path, no_depth: Path, other_body: Path) -> None:
    """Resolve a previous image to its original calibration and keep depth optional."""
    client = RobotClient(session_dir, "left")
    entry = client.read_camera(old_image)
    assert entry["camera"] == "cam_head"
    assert entry["image"] == str(old_image)
    assert entry["depth"] == str(depth_path(client.folder, 10, "cam_head"))
    assert entry["intrinsics"] == [[100, 0, 50], [0, 100, 50], [0, 0, 1]]
    assert entry["extrinsics"][0][3] == 0.10
    assert client.read_camera(no_depth)["depth"] is None
    with TestCase().assertRaisesRegex(RobotError, "is not a camera image of body 'left'"):
        client.read_camera(other_body)
    print("PASS read_camera: original calibration, optional depth, and body ownership")


def check_projection() -> float:
    """Verify all projected endpoints against hand-computed pixels and check perspective depth."""
    intrinsics = np.array([[100, 0, 50], [0, 100, 50], [0, 0, 1]])
    extrinsics = np.eye(4)
    extrinsics[0, 3] = 0.10
    half_turn = math.sqrt(0.5)
    pose = [0.30, 0.0, 1.0, half_turn, 0.0, 0.0, half_turn]
    segments = _project_gripper(pose, intrinsics, extrinsics, 100, 100)
    expected = np.array([
        [[70, 50], [70, 50]], [[73.5, 44], [73.5, 52.5]], [[66.5, 44], [66.5, 52.5]],
        [[73.5, 44], [66.5, 44]], [[70, 50], [70, 55.5]], [[70, 55.5], [68.5, 53.5]],
        [[70, 55.5], [71.5, 53.5]],
    ])
    actual = np.stack([pixels[[0, -1]] for pixels, _ in segments])
    error = float(np.linalg.norm(actual - expected, axis=2).max())
    assert error <= 1.0, error
    sample = _sample_segment(np.array([[0, 0, 1], [0.4, 0, 2]]), intrinsics, 100, 100)
    assert sample is not None
    pixels, depths = sample
    middle = np.argmin(np.abs(pixels[:, 0] - 60.0))
    np.testing.assert_allclose([*pixels[middle], depths[middle]], [60, 50, 4 / 3], atol=1e-6)
    sample = _sample_segment(np.array([[-2, 0, 1], [0.1, 0, 1]]), intrinsics, 100, 100)
    assert sample is not None
    np.testing.assert_allclose(sample[0][[0, -1]], [[0, 50], [60, 50]], atol=1e-6)
    assert _sample_segment(np.array([[0, 0, -1], [0.1, 0, -1]]), intrinsics, 100, 100) is None
    print(f"PASS projection: max endpoint error {error:.6f} px, perspective depth and clipping")
    return error


class ScriptedModel:
    """Answer four model calls and take the preview's input image from the observation result."""

    provider = "scripted"
    api_mode = "chat_completions"
    streaming = True

    def __init__(self, pose: list[float]) -> None:
        self.pose = pose
        self.turn = 0
        self.preview: dict[str, object] | None = None

    async def stream(self, request: ModelRequest) -> AsyncIterator[StreamDone]:
        self.turn += 1
        if self.turn == 1:
            assert "grasp_preview" in {tool.name for tool in request.tools}
            assert request.messages[-1].images
            name, arguments = "read_observation", {"body": "left"}
        elif self.turn == 2:
            observation = json.loads(request.messages[-1].text)
            name = "grasp_preview"
            arguments = {"body": "left", "image": observation["cameras"]["cam_head"]["image"], "pose": self.pose}
        elif self.turn == 3:
            self.preview = json.loads(request.messages[-1].text)
            assert request.messages[-1].images[0].path == self.preview["image"]
            name, arguments = "finish", {"outcome": "success", "reason": "preview generated"}
        else:
            assert self.turn == 4
            message = Message(role="assistant", content=[TextPart(text="Done.")])
            yield StreamDone(response=ModelResponse(message=message))
            return
        call = ToolCall(id=f"call_{self.turn}", name=name, arguments=arguments)
        message = Message(role="assistant", tool_calls=[call])
        yield StreamDone(response=ModelResponse(message=message, finish_reason="tool_calls"))


class PreviewNodeContext:
    """The context used by the real robot agent with a scripted model and a node transcript."""

    run_id = "verify"
    node_id = "preview"
    instance_id = "preview@v0"
    instance_description = "preview the target pose"
    outcomes = RobotAgentNode.outcomes

    def __init__(self, session_dir: Path, model: ScriptedModel, callbacks: CallbackManager) -> None:
        self.session_dir = session_dir
        self.artifacts_dir = session_dir / "runs" / self.run_id / "nodes" / self.node_id / self.instance_id
        self.config = SimpleNamespace(agent=AgentConfig(), memory_md=session_dir / "memory" / "MEMORY.md")
        self.model = model
        self.emitter = CallbackView(callbacks, {
            "run_id": self.run_id, "node_id": self.node_id, "instance_id": self.instance_id,
        })

    def get_model_client(self) -> ModelClient:
        return ModelClient(self.model, callbacks=self.emitter)

    async def wait_for_run_permission(self) -> bool:
        return True

    def peers(self) -> tuple[Peer, ...]:
        return ()

    async def take_messages(self) -> tuple[NodeMessage, ...]:
        return ()


async def check_node_and_compare(session_dir: Path, max_error: float) -> None:
    """Run the node tools, replay an archived image, and export the comparison and metrics."""
    depth = np.ones((100, 100), dtype=np.float32)
    depth[:, :55] = 1.20
    depth[:, 55:63] = 0.80
    depth[:, 63:66] = np.nan
    source = publish_camera(session_dir, "left", 13, 100, 0.10, depth)
    pose = [0.20, 0.20, 1.00, 1.00, 0.00, 0.00, 0.00]
    model = ScriptedModel(pose)
    callbacks = CallbackManager()
    node_context = PreviewNodeContext(session_dir, model, callbacks)
    node_log = node_context.artifacts_dir / "node.log"
    callbacks.add_handler(NodeLog(lambda run_id, node_id, instance_id: node_log))
    node = RobotAgentNode(RobotAgentNode.Params(body="left", task="Show the target grasp on the head camera image."))
    try:
        outcome = await asyncio.wait_for(node.run(node_context), timeout=10)
    finally:
        await callbacks.aclose()
    assert outcome.name == "success" and model.turn == 4
    assert model.preview is not None
    preview = model.preview
    assert isinstance(preview["image"], str) and isinstance(preview["source"], str)
    preview_path = session_dir / preview["image"]
    transcript = node_log.read_text(encoding="utf-8")
    calls = [transcript.index(name) for name in ("read_observation", "grasp_preview", "finish")]
    assert calls == sorted(calls) and preview["image"] in transcript
    assert preview["source"] == source.relative_to(session_dir).as_posix()

    publish_camera(session_dir, "left", 14, 140, 0.20, 0.70)
    ctx = TurnContext.create(session_dir, deps=NodeAgentDeps(node_context), run_id=node_context.run_id)
    replay = await grasp_preview.invoke({"body": "left", "image": preview["source"], "pose": pose}, ctx)
    assert not replay.is_error, replay.content
    assert json.loads(replay.content)["visibility"] == preview["visibility"]
    with Image.open(preview_path) as expected, Image.open(session_dir / replay.images[0]) as actual:
        np.testing.assert_array_equal(np.asarray(actual), np.asarray(expected))
    rgb_only = image_path(body_dir(robot_dir(session_dir), "left"), 12, "cam_head")
    missing_depth = await grasp_preview.invoke({
        "body": "left", "image": rgb_only.relative_to(session_dir).as_posix(), "pose": pose,
    }, ctx)
    assert not missing_depth.is_error, missing_depth.content
    missing_counts = json.loads(missing_depth.content)["visibility"]
    assert missing_counts["visible"] == missing_counts["occluded"] == 0 and missing_counts["unknown"] > 0
    behind = await grasp_preview.invoke({
        "body": "left", "image": preview["source"], "pose": [0.20, 0.20, -0.50, 1.00, 0.00, 0.00, 0.00],
    }, ctx)
    assert not behind.is_error, behind.content
    assert json.loads(behind.content)["visibility"] == {"visible": 0, "occluded": 0, "unknown": 0}

    entry = RobotClient(session_dir, "left").read_camera(source)
    segments = _project_gripper(pose, np.asarray(entry["intrinsics"]), np.asarray(entry["extrinsics"]), 100, 100)
    labels = np.concatenate([_sample_labels(pixels, depths, depth) for pixels, depths in segments])
    columns = np.rint(np.concatenate([pixels[:, 0] for pixels, _ in segments])).astype(int)
    occluded = (55 <= columns) & (columns < 63)
    unknown = (63 <= columns) & (columns < 66)
    visible = ~(occluded | unknown)
    assert occluded.any() and unknown.any() and visible.any()
    assert np.all(labels[occluded] == "occluded") and np.all(labels[unknown] == "unknown")
    assert np.all(labels[visible] == "visible")
    counts = {label: int(np.count_nonzero(labels == label)) for label in ("visible", "occluded", "unknown")}
    assert preview["visibility"] == counts
    metrics = {
        "max_endpoint_error_px": max_error,
        "sample_counts": preview["visibility"],
        "geometry_only": {"occluded_as_visible_rate": 1.0, "visible_retention_rate": 1.0},
        "depth_aware": {
            "occluded_as_visible_rate": float(np.mean(labels[occluded] == "visible")),
            "visible_retention_rate": float(np.mean(labels[visible] == "visible")),
        },
    }

    # Export a crisp non-square (640x480) comparison panel, which also checks non-square row/column indexing.
    wide_depth = np.full((480, 640), 1.20, dtype=np.float32)
    wide_depth[:, 340:372] = 0.80
    wide_depth[:, 372:384] = np.nan
    wide_source = publish_camera(session_dir, "left", 15, 400, 0.10, wide_depth, size=(640, 480))
    wide_rel = wide_source.relative_to(session_dir).as_posix()
    wide_preview = await grasp_preview.invoke({"body": "left", "image": wide_rel, "pose": pose}, ctx)
    assert not wide_preview.is_error, wide_preview.content
    wide_result = json.loads(wide_preview.content)
    assert all(count > 0 for count in wide_result["visibility"].values())
    with Image.open(session_dir / wide_result["image"]) as rendered:
        header_offset = rendered.height - 480
    wide_entry = RobotClient(session_dir, "left").read_camera(wide_source)
    wide_segments = _project_gripper(
        pose, np.asarray(wide_entry["intrinsics"]), np.asarray(wide_entry["extrinsics"]), 640, 480
    )
    baseline = [
        Annotation(kind="line", points=pixels[[0, -1]].tolist(), color="#55ff88") for pixels, _ in wide_segments
    ]
    baseline_image = image_process.fn(ctx, [Panel(image=wide_rel, annotations=baseline)])
    crop = [265, 260, 445, 390]
    preview_crop = [crop[0], crop[1] + header_offset, crop[2], crop[3] + header_offset]
    panels = [
        Panel(image=wide_rel, crop=crop, scale=2.0, label="RGB"),
        Panel(image=baseline_image.images[0], crop=crop, scale=2.0, label="Geometry only"),
        Panel(image=wide_result["image"], crop=preview_crop, scale=2.0, label="Depth aware"),
    ]
    comparison = image_process.fn(ctx, panels)
    copyfile(session_dir / comparison.images[0], session_dir / "comparison.png")
    write_json(session_dir / "metrics.json", metrics)
    print("PASS robot_agent: tool calls, PNG, node.log, non-square comparison, and archived image replay")
    print(json.dumps(metrics, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work_dir", type=Path, help="directory for the generated conversation and results")
    args = parser.parse_args()
    args.work_dir.mkdir(parents=True, exist_ok=True)
    session_dir = Path(mkdtemp(prefix="grasp-preview-", dir=args.work_dir.resolve()))
    check_read_camera(session_dir, *check_locate_pixels(session_dir))
    max_error = check_projection()
    asyncio.run(check_node_and_compare(session_dir, max_error))
    print(f"Artifacts: {session_dir}")


if __name__ == "__main__":
    main()
