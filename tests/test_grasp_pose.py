"""Check the pose request and its rendering with a two-finger gripper of known dimensions."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import trimesh
from PIL import Image
from pydantic import ValidationError

from emerge.graph.messages import NodeMessage
from emerge.nodes.grasp_preview import GraspPreviewNode
from emerge.nodes.grasp_preview.gripper import Gripper


class PosePreviewTest(unittest.IsolatedAsyncioTestCase):
    """One overhead camera, with its x axis along body y and its origin translated."""

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.session = Path(folder.name)
        body = self.session / 'robot/x5'
        tick = body / 'obs/7'
        tick.mkdir(parents=True)
        trimesh.creation.box([0.08, 0.01, 0.02]).export(body / 'finger.stl')
        parts = [dict(mesh='robot/x5/finger.stl', pose=[-0.04, sign * 0.005, 0, 1, 0, 0, 0],
                      opening=[0, sign * 0.04, 0]) for sign in (-1, 1)]
        record = dict(arms={'arm': 'arm'}, actions={}, cameras={'top': 'overhead'}, grippers={'arm': parts})
        (body / 'body.json').write_text(json.dumps(record))
        self.rgb = np.full((200, 320, 3), 128, np.uint8)
        Image.fromarray(self.rgb).save(tick / 'top.jpg')
        self.depth = np.ones(self.rgb.shape[:2], np.float32)
        np.savez(tick / 'top.npz', depth=self.depth)
        self.k = np.array([[500, 0, 150], [0, 450, 80], [0, 0, 1]])
        camera = dict(image='robot/x5/obs/7/top.jpg', depth='robot/x5/obs/7/top.npz', intrinsics=self.k.tolist(),
                      extrinsics=[[0, -1, 0, 1], [1, 0, 0, 2], [0, 0, 1, 0.1], [0, 0, 0, 1]])
        (tick / 'observation.json').write_text(json.dumps(dict(tick=7, cameras={'top': camera})))
        self.request = dict(body='x5', arm='arm', image=camera['image'])
        self.gripper = Gripper([dict(part, mesh=str(body / 'finger.stl')) for part in parts], 1.0)

    def test_request(self) -> None:
        pose = [0, 0, 0.5, 1, 0, 0, 0]
        for fields in [{}, dict(pose=pose, target='cup'), dict(pose=[0] * 7), dict(pose=pose[:-1]),
                       dict(pose=[float('nan'), *pose[1:]])]:
            with self.subTest(fields=fields), self.assertRaises(ValidationError):
                GraspPreviewNode.Request(**self.request, **fields)
        self.assertEqual(GraspPreviewNode.Request(**self.request, target='cup').target, 'cup')

    async def test_snapshot_and_reply(self) -> None:
        # Camera coordinates (0.05, 0.02, 0.5) put the midpoint at (200, 98), body y along camera x.
        ctx = MagicMock(session_dir=self.session, node_id='preview', instance_id='preview@v1')
        ctx.ref_dir.side_effect = lambda ref: self.session / ref.folder / ref.key
        ctx.send_message = AsyncMock()
        ctx.iter_messages.return_value.__aiter__.return_value = [
            NodeMessage(sender='op', seq=i, timestamp=0, content_time=i, data={**self.request, **fields})
            for i, fields in enumerate([dict(target='cup'), dict(pose=[0.98, 2.05, 0.6, 1, 0, 0, 0])], 1)
        ]
        with patch('model_services.ModelClient.infer') as infer:
            await GraspPreviewNode().run(ctx)
            infer.assert_not_called()
        rejection, reply = ctx.send_message.await_args_list
        self.assertIn('wrist', rejection.kwargs['text'])
        self.assertEqual(reply.args, ('op',))
        self.assertEqual(reply.kwargs['refs'][0].key, '2')
        image = np.asarray(Image.open(self.session / 'previews/2/preview.png'))
        self.assertEqual(image.shape, self.rgb.shape)
        for u in (160, 200, 240):
            np.testing.assert_array_equal(image[98, u], [255, 227, 64])
        np.testing.assert_array_equal(image[140, 200], [255, 110, 36])
        np.testing.assert_array_equal(image[10, 10], self.rgb[10, 10])

    def test_depth_and_missing_measurements(self) -> None:
        pose = np.eye(4)
        pose[2, 3] = 0.5
        # Intersect the same finger with three different depth maps away from the guides.
        values = []
        for depth in (1.0, 0.3, np.nan):
            image = self.gripper.draw_pose(self.rgb, self.depth * depth, self.k, pose, 0.08)
            values.append(int(image[121, 110, 0]))
        self.assertLess(values[0], values[1])
        self.assertLess(values[1], 128)
        self.assertEqual(values[0], values[2])

    def test_out_of_view(self) -> None:
        for position in [(0, 0, -1), (0, 0, 0.01), (1, 0, 0.5)]:
            pose = np.eye(4)
            pose[:3, 3] = position
            self.assertIsNone(self.gripper.draw_pose(self.rgb, self.depth, self.k, pose, 0.08))
