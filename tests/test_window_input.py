"""A grasp preview reply carries the source observation tick into the operating node's model request."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncIterator
from functools import partial
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest
from PIL import Image

from emerge.agent.state import TurnContext
from emerge.callbacks import EventEmitter
from emerge.config import load_config
from emerge.graph.edge import Connection
from emerge.graph.graph import Graph, NodeSpec
from emerge.graph.messages import NodeMessage
from emerge.graph.node import NodeContext
from emerge.graph.registry import NodeLocator, NodeRegistry
from emerge.models.client import ModelClient
from emerge.models.types import Message, ModelRequest, ModelResponse, StreamDone, StreamEvent
from emerge.storage.artifacts import ref_dir
from emerge.storage.sqlite import SqliteStorage


@pytest.mark.parametrize("tick", [0, 42])
def test_preview_reply_exposes_source_observation_tick(
    tick: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = asyncio.run(_capture_model_request(tmp_path, monkeypatch, tick))
    reply = next(message for message in request.messages if message.text.startswith("[From preview]\n"))

    assert reply.images
    assert json.loads(reply.text.splitlines()[-1])["observation_tick"] == tick


async def _capture_model_request(session_dir: Path, monkeypatch: pytest.MonkeyPatch, tick: int) -> ModelRequest:
    with monkeypatch.context() as imports:
        if sys.platform == "win32":
            # The fake RobotClient reads a fixed snapshot and never takes a robot file lock.
            imports.setitem(sys.modules, "fcntl", ModuleType("fcntl"))
        from emerge.nodes import GraspPreviewNode, RobotAgentNode
        from emerge.nodes.grasp_preview import node as preview_node
        from emerge.nodes.robot_agent.agent import RobotAgent
        from emerge.runtime.supervisor import Supervisor

    image_path = Path(f"robot/arm_bot/obs/{tick}/wrist.jpg")
    _prepare_observation(session_dir, image_path, preview_node, monkeypatch)

    config = load_config(Path(__file__).resolve().parents[1] / "emerge" / "workspace_template")
    registry = NodeRegistry()
    for node_type in (RobotAgentNode, GraspPreviewNode):
        registry.register(node_type, NodeLocator(origin="module", module=node_type.__module__))
    operation = NodeSpec(id="operator", type="robot_agent")
    preview = NodeSpec(id="preview", type="grasp_preview")
    graph = Graph(nodes=(operation, preview), connections=(Connection(node=operation.id, peer=preview.id),))
    callbacks = Mock(spec=EventEmitter)
    storage = await SqliteStorage.open(session_dir)
    supervisor = Supervisor(storage, callbacks, config, registry)
    # Keep the node calls in this process so the camera and model doubles apply on Windows.
    monkeypatch.setattr(supervisor, "_launch", AsyncMock())
    try:
        await storage.create_session("window-input")
        run_id = (await storage.create_run()).id
        await supervisor.start(graph, run_id)
        _, preview_request, _ = await supervisor.deliver(
            preview.id,
            sender=Mock(node_id=operation.id, instance_id=operation.instance_id, acts_on_environment=True),
            data={"body": "arm_bot", "arm": "left_arm", "image": image_path.as_posix(), "target": "cup"},
        )

        async def preview_inbox() -> AsyncIterator[NodeMessage]:
            yield preview_request

        reply_to = Mock(node_id=preview.id, instance_id=preview.instance_id, acts_on_environment=False)
        refs = partial(ref_dir, session_dir, run_id)
        preview_context = Mock(
            spec=NodeContext, node_id=preview.id, instance_id=preview.instance_id, session_dir=session_dir,
        )
        preview_context.iter_messages.side_effect = preview_inbox
        preview_context.ref_dir.side_effect = refs
        preview_context.send_message.side_effect = partial(supervisor.deliver, sender=reply_to)
        await GraspPreviewNode().run(preview_context)

        queued = await storage.queued_node_messages(run_id, instance_id=operation.instance_id)
        assert len(queued) == 1
        model = Mock(spec=ModelClient)
        requests: list[ModelRequest] = []

        async def capture(request: ModelRequest) -> AsyncIterator[StreamEvent]:
            requests.append(request)
            yield StreamDone(response=ModelResponse(message=Message(role="assistant")))

        model.stream.side_effect = capture
        model.for_side.return_value = model
        model.estimate_tokens.return_value = 0
        operation_context = Mock(
            spec=NodeContext, node_id=operation.id, instance_id=operation.instance_id, session_dir=session_dir,
            artifacts_dir=session_dir / "operator", run_id=run_id, config=config, emitter=callbacks,
        )
        operation_context.get_model_client.return_value = model
        operation_context.peers.return_value = ()
        operation_context.wait_for_run_permission.return_value = True
        operation_context.take_messages.return_value = (queued[0].message,)
        operation_context.ref_dir.side_effect = refs
        agent = RobotAgent(operation_context)
        turn = TurnContext.create(session_dir, deps=agent.deps, run_id=run_id)
        await agent.loop.run_turn("Inspect the preview result.", turn, boundary_hook=agent._at_boundary)
        (request,) = requests
        return request
    finally:
        await supervisor.shutdown()
        await storage.aclose()


def _prepare_observation(
    session_dir: Path, image_path: Path, preview_node: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = session_dir / image_path
    image.parent.mkdir(parents=True)
    Image.new("RGB", (8, 8)).save(image)
    depth = image.with_name("wrist_depth.npz")
    np.savez(depth, depth=np.ones((8, 8), dtype=np.float32))
    robot = Mock(folder=session_dir / "robot" / "arm_bot")
    robot.read_camera.return_value = {
        "camera": "wrist", "image": str(image), "depth": str(depth),
        "intrinsics": np.eye(3), "extrinsics": np.eye(4),
    }
    robot.read_body.return_value = {
        "cameras": {"wrist": "on the wrist of left_arm"}, "grippers": {"left_arm": ["gripper"]},
    }
    robot.read_state.return_value = {"arms": {"left_arm": {"ee_pose": [0, 0, 0, 0, 0, 0, 1], "gripper": 1.0}}}
    monkeypatch.setattr(preview_node, "RobotClient", Mock(return_value=robot))
    gripper = Mock(tip=0.0, width=0.08)
    gripper.raster.return_value = (np.full((8, 8), -1.0),)
    gripper.check.return_value = (np.empty(0, dtype=int), np.empty(0, dtype=int))
    monkeypatch.setattr(preview_node, "Gripper", Mock(return_value=gripper))

    mask = np.zeros((8, 8), dtype=bool)
    mask[2:6, 2:6] = True
    sam3 = Mock(
        infer=AsyncMock(return_value={"scores": [1.0], "masks": [mask], "boxes": [[2, 2, 5, 5]]}),
        close=AsyncMock(),
    )
    graspnet = Mock(
        infer=AsyncMock(return_value={
            "rotations": np.empty((0, 3, 3)), "translations": np.empty((0, 3)), "depths": np.empty(0),
            "widths": np.empty(0), "scores": np.empty(0),
        }),
        close=AsyncMock(),
    )
    monkeypatch.setattr(preview_node, "ModelClient", Mock(side_effect=[sam3, graspnet]))

