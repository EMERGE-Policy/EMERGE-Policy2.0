"""Replay the GraspNet RGB-D example with RoboDojo's X5 meshes and a known camera-to-body transform.

Run from the repository root with `python tests/replay_grasp_pose.py ../temp/replay`.
The driver reads its normal URDF. Only the live arm configuration and the node's message transport are simulated.
"""

import asyncio
import json
import sys
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import numpy as np
import yaml
from PIL import Image
from scipy.io import loadmat

from emerge.graph.messages import NodeMessage
from emerge.nodes.grasp_preview import GraspPreviewNode
from emerge.nodes.grasp_preview.gripper import Gripper
from robot.base.protocol.frames import matrix_pose
from robot.robodojo.driver import RoboDojoDriver


def replay(folder: Path) -> None:
    """Render two proposed orientations about the same fingertip midpoint on the banana."""
    assets = Path('third_party/RoboDojo/Assets/Robots/x5').resolve()
    config = yaml.safe_load((assets / 'robot_config.yml').read_text())
    config['urdf_path'] = assets / config['urdf_path']
    config['ee_link_name'] = config['ee_link']
    driver = Mock()
    driver._robot.return_value = SimpleNamespace(**config)
    parts = [asdict(part) for part in RoboDojoDriver.gripper(driver, 'arm')]
    gripper = Gripper(parts, 1.0)
    body = folder / 'robot/x5'
    tick = body / 'obs/1'
    tick.mkdir(parents=True, exist_ok=True)
    record = dict(arms={'arm': 'X5'}, actions={}, cameras={'top': 'overhead'}, grippers={'arm': parts})
    (body / 'body.json').write_text(json.dumps(record, default=str))
    example = Path('third_party/graspnet-baseline/doc/example_data')
    meta = loadmat(example / 'meta.mat')
    k = meta['intrinsic_matrix']
    depth = np.asarray(Image.open(example / 'depth.png'), np.float32) / float(meta['factor_depth'].item())
    depth[depth == 0] = np.nan
    np.savez(tick / 'top_depth.npz', depth=depth)
    Image.open(example / 'color.png').convert('RGB').save(tick / 'top.jpg', quality=97)
    to_body = np.array([[0, -1, 0, 0.4], [-1, 0, 0, 0.1], [0, 0, -1, 0.6], [0, 0, 0, 1]])
    camera = dict(image='robot/x5/obs/1/top.jpg', depth='robot/x5/obs/1/top_depth.npz',
                  intrinsics=k.tolist(), extrinsics=to_body.tolist())
    (tick / 'observation.json').write_text(json.dumps(dict(tick=1, cameras={'top': camera})))
    center = np.linalg.solve(k, [500, 240, 1]) * (depth[240, 500] + 0.02)
    offset = gripper.between.mean(0)
    offset[0] = gripper.tip
    messages = []
    for seq, angle in enumerate((65, -25), 1):
        a = np.deg2rad(angle)
        x = np.array([0.6 * np.cos(a), 0.6 * np.sin(a), 0.8])
        y = np.array([-np.sin(a), np.cos(a), 0])
        pose = np.eye(4)
        pose[:3, :3] = np.column_stack((x, y, np.cross(x, y)))
        pose[:3, 3] = center - pose[:3, :3] @ offset
        request = dict(body='x5', arm='arm', image=camera['image'], pose=matrix_pose(to_body @ pose))
        messages.append(NodeMessage(sender='op', seq=seq, timestamp=0, content_time=seq, data=request))
    ctx = MagicMock(session_dir=folder, node_id='preview', instance_id='preview@v1')
    ctx.iter_messages.return_value.__aiter__.return_value = messages
    ctx.ref_dir.side_effect = lambda ref: folder / ref.folder / ref.key
    ctx.send_message = AsyncMock()
    asyncio.run(GraspPreviewNode().run(ctx))
    for reply in ctx.send_message.await_args_list:
        print(reply.kwargs['text'])
        ref, = reply.kwargs['refs']
        image = Image.open(ctx.ref_dir(ref) / 'preview.png')
        assert image.size == depth.shape[::-1] and image.getpixel((500, 240)) == (255, 227, 64)
    assert ctx.send_message.await_count == len(messages)


if __name__ == '__main__':
    replay(Path(sys.argv[1]).resolve())
