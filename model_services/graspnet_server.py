"""GraspNet as a model service: the points one camera sees in, grasps of a two-finger parallel gripper out.

    payload   {"points": N×3 float32}: the scene as one depth camera saw it, in that camera's frame (OpenCV's:
              x right, y down, z along the line of sight), metres
    result    {"scores": M, "widths": M, "depths": M, "rotations": M×3×3, "translations": M×3}, float32, in the same
              frame

A grasp's rotation has as columns where the gripper's axes point: x the direction it approaches along, y the
direction its fingers close along, z = x × y. Its translation lies on the approach axis, at the object's surface
roughly; the fingertips reach `depths` beyond it along x, from 1 to 4 cm. `widths` is how far apart GraspNet
reckons the fingers have to be, metres, without the 20% the baseline's decoder adds to it for room
(models/graspnet.py, `pred_decode`); a grasp's own gripper is the caller's to check. The decoder caps a width at
10 cm with that 20% in, so a width of about 8.3 cm here means that much or more. A score ranks grasps against each
other and can pass 1; it is no probability. The grasps are the network's raw candidates, one for each point it
judged to be on an object: neither checked against any gripper's real shape nor thinned out, which is the caller's
to do with its own gripper.

It runs the official baseline (third_party/graspnet-baseline) with its RealSense weights, without fine-tuning.
The network takes POINTS points: a larger cloud is sampled down, a smaller one repeated, with a fixed seed, so the
same cloud gives the same grasps. Its modules import one another by name, so its models/ folder goes on sys.path
when loading; its compiled ops (pointnet2, knn) are installed in the environment. Loading takes about 3 s and
0.7 GB of GPU memory; a request then about 0.06 s on an L40, after one warm-up request at load.

    python -m model_services.graspnet_server        serve it on its port, as config.json says
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import numpy as np

from model_services.config import ROOT, read_config
from model_services.protocol import ServiceDescriptor, ServiceError
from model_services.server import serve

DESCRIPTOR = ServiceDescriptor("graspnet", "emerge.graspnet.request.v1", "emerge.graspnet.response.v2")

# The number of points the network takes.
POINTS = 20000
# How much the baseline's decoder widens a width for room (models/graspnet.py, `pred_decode`): taken off again.
_DECODER_ROOM = 1.2
# The baseline's folder of model code.
_MODELS = ROOT / "third_party" / "graspnet-baseline" / "models"


class GraspNetModel:
    """The GraspNet baseline, with its weights at `checkpoint`."""

    descriptor = DESCRIPTOR

    def __init__(self, checkpoint: Path) -> None:
        self.checkpoint = checkpoint
        self._network: Any = None

    @property
    def model_id(self) -> str:
        return self.checkpoint.name

    def load(self) -> None:
        import torch

        sys.path.insert(0, str(_MODELS))
        from graspnet import GraspNet

        # The configuration the released weights were trained with (the baseline's demo.py).
        network = GraspNet(
            input_feature_dim=0, num_view=300, num_angle=12, num_depth=4, cylinder_radius=0.05, hmin=-0.02,
            hmax_list=[0.01, 0.02, 0.03, 0.04], is_training=False,
        )
        weights = torch.load(self.checkpoint, map_location="cpu", weights_only=False)["model_state_dict"]
        network.load_state_dict(weights)
        self._network = network.cuda().eval()
        # The first request builds the CUDA kernels and takes ten times as long: done here, not on a client's time.
        self.infer({"points": np.random.default_rng(0).uniform(-0.2, 0.2, (POINTS, 3)) + [0, 0, 0.5]})

    def infer(self, payload: dict[str, Any]) -> dict[str, Any]:
        import torch
        from graspnet import pred_decode

        points = payload.get("points")
        if not isinstance(points, np.ndarray) or points.ndim != 2 or points.shape[1] != 3 or len(points) == 0:
            raise ServiceError("INVALID_REQUEST", "points must be an N×3 array of at least one point")
        chosen = np.random.default_rng(0).choice(len(points), POINTS, replace=len(points) < POINTS)
        cloud = torch.from_numpy(points[chosen].astype(np.float32)).cuda()[None]
        with torch.inference_mode():
            grasps = pred_decode(self._network({"point_clouds": cloud}))[0].float().cpu().numpy()
        # One row a grasp: score, width, height, depth, the rotation's 9 entries (row by row), the translation, and
        # an object id the network never fills.
        return {
            "scores": grasps[:, 0],
            "widths": grasps[:, 1] / _DECODER_ROOM,
            "depths": grasps[:, 3],
            "rotations": grasps[:, 4:13].reshape(-1, 3, 3),
            "translations": grasps[:, 13:16],
        }

    def close(self) -> None:
        import torch

        self._network = None
        torch.cuda.empty_cache()


if __name__ == "__main__":
    config = read_config().services["graspnet"]
    serve(GraspNetModel(config.checkpoint_path), config.port)
