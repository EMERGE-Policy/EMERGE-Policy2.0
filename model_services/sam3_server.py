"""SAM3 as a model service: an image and a phrase in, the masks of whatever in the image the phrase names out.

    payload   {"image": H×W×3 uint8 RGB, "prompt": "white bottle"}
    result    {"masks": N×H×W bool, "boxes": N×4 float32, "scores": N float32}

One entry per instance found, best first: its mask at the image's own size, its box [x0, y0, x1, y1] in pixels of
the image, its score from 0 to 1. Instances under CONFIDENCE are left out, so N may be 0.

It runs SAM3's own image API (`Sam3Processor`, third_party/sam3) under bfloat16 autocast with TF32 on, as SAM3's
examples run it; the image model's MLPs compute in bfloat16 and need it. The weights are those config.json names,
loaded from disk, never fetched. Loading takes about 15 s and 5.5 GB of GPU memory; a request then about 0.12 s on
an L40, after one warm-up request at load.

    python -m model_services.sam3_server        serve it on its port, as config.json says
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np

from model_services.config import read_config
from model_services.protocol import ServiceDescriptor, ServiceError
from model_services.server import serve

DESCRIPTOR = ServiceDescriptor("sam3", "emerge.sam3.request.v1", "emerge.sam3.response.v1")

# The lowest score an instance is kept with.
CONFIDENCE = 0.5


class Sam3Model:
    """SAM3's image model, with its weights at `checkpoint`."""

    descriptor = DESCRIPTOR

    def __init__(self, checkpoint: Path) -> None:
        self.checkpoint = checkpoint
        self._processor: Any = None

    @property
    def model_id(self) -> str:
        return self.checkpoint.name

    def load(self) -> None:
        import torch
        from sam3.model.sam3_image_processor import Sam3Processor
        from sam3.model_builder import build_sam3_image_model

        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True
        model = build_sam3_image_model(checkpoint_path=str(self.checkpoint), load_from_HF=False, device="cuda")
        self._processor = Sam3Processor(model, confidence_threshold=CONFIDENCE)
        # The first request compiles kernels and takes five times as long: done here, not on a client's time.
        self.infer({"image": np.zeros((480, 640, 3), np.uint8), "prompt": "object"})

    def infer(self, payload: dict[str, Any]) -> dict[str, Any]:
        import torch
        from PIL import Image

        image, prompt = payload.get("image"), payload.get("prompt")
        if not isinstance(image, np.ndarray) or image.dtype != np.uint8 or image.ndim != 3 or image.shape[2] != 3:
            raise ServiceError("INVALID_REQUEST", "image must be an H×W×3 uint8 RGB array")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ServiceError("INVALID_REQUEST", "prompt must be a phrase naming what to find")
        with torch.autocast("cuda", dtype=torch.bfloat16):
            state = self._processor.set_image(Image.fromarray(image))
            found = self._processor.set_text_prompt(prompt=prompt.strip(), state=state)
        order = torch.argsort(found["scores"].float(), descending=True)
        return {
            "masks": found["masks"][order, 0].cpu().numpy(),
            "boxes": found["boxes"][order].float().cpu().numpy(),
            "scores": found["scores"][order].float().cpu().numpy(),
        }

    def close(self) -> None:
        import torch

        self._processor = None
        torch.cuda.empty_cache()


if __name__ == "__main__":
    config = read_config().services["sam3"]
    serve(Sam3Model(config.checkpoint_path), config.port)
