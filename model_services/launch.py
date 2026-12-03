"""`ModelServices`: every model service config.json names, run for a front end, each as a process of its own.

`start()` looks at each service's port first. A service already answering there (another front end's, or one
started by hand with `python -m model_services`) is used as it is and left running at the end; a port that
something else answers is reported, and nothing is started on it; otherwise the service is started as
`python -m model_services.<name>_server` with this interpreter, its `gpu` as CUDA_VISIBLE_DEVICES, and its output
appended to `<log_dir>/<name>.log`, or going to this process's own output when there is no `log_dir`. `stop()`
stops the ones it started, the way Ctrl+C does, and waits for them; one that has not ended in time is killed.

How each stands, by `statuses()`:

    starting   started, its model still loading (or its process not listening yet)
    ready      serving
    failed     its model could not load, or its port is someone else's; the detail says which
    exited     its process has ended, or the service found running stopped answering

`statuses()` reads each one's /healthz, a few milliseconds each: a front end looks every second or so.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import httpx

from model_services.config import HOST, ROOT, ServiceName, read_config
from model_services.protocol import HEALTH_PATH, HEALTH_SCHEMA

# How a service stands, at one look.
ServicePhase = Literal["starting", "ready", "failed", "exited"]

# How long one look at a service's /healthz may take, in seconds.
_HEALTH_TIMEOUT = 2.0


@dataclass(frozen=True, slots=True)
class ServiceStatus:
    """How one service stands, at one look."""

    phase: ServicePhase
    # Why, for "failed" and "exited"; empty otherwise.
    detail: str = ""


class ModelServices:
    """The services of config.json, as one front end runs them; their output goes to `log_dir`, if given."""

    def __init__(self, log_dir: Path | None = None) -> None:
        self.config = read_config()
        self.log_dir = log_dir
        # The processes started here, by service, the ones `stop()` stops, with the file each one's output goes to.
        self._started: dict[ServiceName, tuple[subprocess.Popen[bytes], Path | None]] = {}
        # Services nothing was started for because their port is taken, with what took it.
        self._taken: dict[ServiceName, str] = {}

    @property
    def started(self) -> dict[ServiceName, Path | None]:
        """The services started here, which `stop()` stops, each with the file its output is appended to; None
        when it goes to this process's own output."""
        return {name: log for name, (_, log) in self._started.items()}

    async def start(self) -> None:
        """Start every service that is not running yet; return without waiting for any to be ready."""
        if self.log_dir is not None:
            self.log_dir.mkdir(parents=True, exist_ok=True)
        async with httpx.AsyncClient(timeout=_HEALTH_TIMEOUT, trust_env=False) as client:
            for name, service in self.config.services.items():
                document = await _health(client, service.port)
                if document is not None:
                    if document.get("service") != name:
                        holder = document.get("service") or "another program"
                        self._taken[name] = f"port {service.port} is taken by {holder}"
                    continue
                environment = dict(os.environ)
                if service.gpu is not None:
                    environment["CUDA_VISIBLE_DEVICES"] = service.gpu
                path = self.log_dir / f"{name}.log" if self.log_dir is not None else None
                with path.open("ab") if path is not None else nullcontext() as log:
                    process = subprocess.Popen(
                        [sys.executable, "-m", f"model_services.{name}_server"],
                        cwd=ROOT,
                        env=environment,
                        stdin=subprocess.DEVNULL,
                        stdout=log,
                        stderr=subprocess.STDOUT if log is not None else None,
                        # Its own process group: a Ctrl+C at the terminal is the front end's to handle.
                        start_new_session=True,
                    )
                self._started[name] = (process, path)

    async def statuses(self) -> dict[ServiceName, ServiceStatus]:
        """How every service stands now, in config.json's order."""
        statuses: dict[ServiceName, ServiceStatus] = {}
        async with httpx.AsyncClient(timeout=_HEALTH_TIMEOUT, trust_env=False) as client:
            for name, service in self.config.services.items():
                process = self._started[name][0] if name in self._started else None
                if name in self._taken:
                    statuses[name] = ServiceStatus("failed", self._taken[name])
                elif process is not None and process.poll() is not None:
                    statuses[name] = ServiceStatus("exited", f"its process ended with code {process.returncode}")
                elif (document := await _health(client, service.port)) is None:
                    statuses[name] = ServiceStatus("starting") if process is not None else ServiceStatus(
                        "exited", "the service found running stopped answering"
                    )
                elif document["state"] in ("starting", "ready"):
                    statuses[name] = ServiceStatus(document["state"])
                elif document["state"] == "failed":
                    statuses[name] = ServiceStatus("failed", document["detail"])
                else:
                    statuses[name] = ServiceStatus("exited", "it is stopping")
        return statuses

    def stop(self, timeout: float = 30.0) -> None:
        """Stop the services started here the way Ctrl+C does, and wait; kill those not ended within `timeout`
        seconds. Blocks; services found running are left alone."""
        for process, _ in self._started.values():
            if process.poll() is None:
                process.send_signal(signal.SIGINT)
        deadline = time.monotonic() + timeout
        for process, _ in self._started.values():
            try:
                process.wait(max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


async def _health(client: httpx.AsyncClient, port: int) -> dict[str, Any] | None:
    """What answers /healthz on `port`: a model service's description, {} for any other program, None for nothing."""
    try:
        response = await client.get(f"http://{HOST}:{port}{HEALTH_PATH}")
    except httpx.TransportError:
        return None
    try:
        document = response.json()
    except ValueError:
        return {}
    return document if isinstance(document, dict) and document.get("schema") == HEALTH_SCHEMA else {}
