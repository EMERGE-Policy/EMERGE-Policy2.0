"""config.json: which model services there are, and where each one runs.

    {"services": {"sam3": {"port": 8002, "gpu": "GPU-ea1e8fa8-...", "checkpoint": "checkpoints/sam3/sam3.pt"}, ...}}

    port         the port of this machine it listens on (HOST), for /healthz and its websocket
    gpu          the GPU it runs on, as CUDA_VISIBLE_DEVICES takes it: an index or, better, a UUID
                 (nvidia-smi -L), which names the same card whatever else is visible. Left out, it runs on
                 what its launcher sees
    checkpoint   its weights, relative to the repository's root; checkpoints/ is not under version control

A service's name is also its server's module, `model_services.<name>_server`, which is what the launcher runs.
Every service listed is started with the front end; there is no other switch.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

CONFIG_PATH = Path(__file__).resolve().with_name("config.json")
# The repository's root, which checkpoint paths are relative to.
ROOT = Path(__file__).resolve().parents[1]
# Where every service listens: this machine only.
HOST = "127.0.0.1"

ServiceName = Literal["sam3", "graspnet"]


class ServiceConfig(BaseModel):
    """Where one service runs, and on what."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    port: int = Field(ge=1, le=65535)
    gpu: str | None = None
    checkpoint: str

    @property
    def checkpoint_path(self) -> Path:
        return ROOT / self.checkpoint


class ServicesConfig(BaseModel):
    """Every service, by name."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    services: dict[ServiceName, ServiceConfig]


def read_config() -> ServicesConfig:
    """config.json, as it is now."""
    return ServicesConfig.model_validate_json(CONFIG_PATH.read_text(encoding="utf-8"))
