"""`ModelServer`: one model, served on one port of this machine, as `protocol` describes.

The server binds its port first and loads the model after, so a launcher can watch it come up: /healthz says
"starting" while the model loads, "ready" once it serves, "failed" when it could not load (the process stays up to
say so), "draining" once it is stopping. The model lives on one thread of its own: loading, every request and
closing run there in turn, never two at once, so a model need not be thread-safe and its GPU context stays on one
thread. Requests from several connections queue for it.

SIGINT and SIGTERM stop it: it takes no new connection, lets the request under way finish, closes the model and
exits. A stop while the model is still loading waits for the load first; a launcher that cannot wait kills it.

What a model raises for a payload it cannot take (`ServiceError` INVALID_REQUEST) goes back to the client as it
is; anything else it raises is logged with its traceback and answered as INFERENCE_FAILED. The log has one line
per request, never payloads.

    python -m model_services.<name>_server       what the launcher runs: `serve(model, port)` at its end
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import signal
import time
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from typing import Any, Protocol
from uuid import uuid4

import websockets
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed
from websockets.legacy.server import WebSocketServerProtocol

from model_services.config import HOST
from model_services.protocol import (
    HEALTH_PATH,
    HEALTH_SCHEMA,
    MAX_MESSAGE_BYTES,
    PROTOCOL_VERSION,
    ServiceDescriptor,
    ServiceError,
    ServiceState,
    pack,
    unpack,
)

logger = logging.getLogger(__name__)


class ModelAdapter(Protocol):
    """A model as `ModelServer` serves it.

    `load`, `infer` and `close` run on the server's model thread, one at a time, in that order. The constructor
    only takes what loading needs; the model's packages are imported in `load`, so a client can import the module
    for its `DESCRIPTOR` without them. A payload the model cannot take raises `ServiceError` INVALID_REQUEST.
    """

    @property
    def descriptor(self) -> ServiceDescriptor:
        """What the service is."""
        ...

    @property
    def model_id(self) -> str:
        """The weights it loads, as its description names them."""
        ...

    def load(self) -> None: ...

    def infer(self, payload: dict[str, Any]) -> dict[str, Any]: ...

    def close(self) -> None: ...


class ModelServer:
    """`model`, served on `port` until a signal stops it."""

    def __init__(self, model: ModelAdapter, port: int) -> None:
        self.model = model
        self.port = port
        # This start of the service: a client that reconnects can tell it was restarted.
        self.instance_id = uuid4().hex
        self.state: ServiceState = "starting"
        # Why it is not serving, for "failed"; empty otherwise.
        self.detail = ""
        self._thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix=model.descriptor.service)

    async def run(self) -> None:
        """Serve until SIGINT or SIGTERM, then close the model."""
        loop = asyncio.get_running_loop()
        stop = asyncio.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        name = self.model.descriptor.service
        async with websockets.serve(
            self._serve, HOST, self.port, process_request=self._health, compression=None, max_size=MAX_MESSAGE_BYTES
        ):
            logger.info("%s listening on %s:%d, loading %s", name, HOST, self.port, self.model.model_id)
            started = time.monotonic()
            try:
                await loop.run_in_executor(self._thread, self.model.load)
            except Exception:  # a model that cannot load leaves the service up, saying so on /healthz
                logger.exception("%s failed to load", name)
                self.state, self.detail = "failed", "the model failed to load; the service's log says why"
            else:
                self.state = "ready"
                logger.info("%s ready in %.1f s", name, time.monotonic() - started)
            await stop.wait()
            self.state = "draining"
            logger.info("%s stopping", name)
        await loop.run_in_executor(self._thread, self.model.close)
        self._thread.shutdown()

    def _description(self) -> dict[str, Any]:
        """The service's description, as /healthz and a websocket's first message carry it."""
        descriptor = self.model.descriptor
        return {
            "protocol_version": PROTOCOL_VERSION,
            "service": descriptor.service,
            "input_schema": descriptor.input_schema,
            "output_schema": descriptor.output_schema,
            "model_id": self.model.model_id,
            "instance_id": self.instance_id,
            "state": self.state,
            "detail": self.detail,
        }

    async def _health(self, path: str, headers: Headers) -> tuple[HTTPStatus, list[tuple[str, str]], bytes] | None:
        """/healthz's answer; None lets any other path go on to the websocket handshake."""
        if path != HEALTH_PATH:
            return None
        status = HTTPStatus.OK if self.state == "ready" else HTTPStatus.SERVICE_UNAVAILABLE
        body = json.dumps({"schema": HEALTH_SCHEMA, **self._description()}).encode()
        return status, [("Content-Type", "application/json")], body

    async def _serve(self, websocket: WebSocketServerProtocol) -> None:
        """One connection: the description first, then a reply to every request, in turn: the model's result, or
        why there is none."""
        name, schema = self.model.descriptor.service, self.model.descriptor.input_schema
        loop = asyncio.get_running_loop()
        with contextlib.suppress(ConnectionClosed):
            await websocket.send(pack({"type": "metadata", **self._description()}))
            async for message in websocket:
                request_id = None
                started = time.monotonic()
                try:
                    try:
                        request = unpack(message)
                    except ValueError as e:
                        raise ServiceError("INVALID_REQUEST", str(e)) from None
                    if not isinstance(request, dict) or not isinstance(request.get("payload"), dict):
                        raise ServiceError("INVALID_REQUEST", "a request is an object with a request_id and a payload")
                    request_id = request.get("request_id")
                    if request.get("protocol_version") != PROTOCOL_VERSION or request.get("input_schema") != schema:
                        raise ServiceError(
                            "MISMATCH", f"this is {name}, taking {schema!r} under protocol {PROTOCOL_VERSION}"
                        )
                    if self.state != "ready":
                        raise ServiceError("NOT_READY", f"{name} is {self.state}")
                    try:
                        result = await loop.run_in_executor(self._thread, self.model.infer, request["payload"])
                    except ServiceError:
                        raise
                    except Exception:  # the model's own failure is the request's, not the server's
                        logger.exception("%s failed on request %s", name, request_id)
                        raise ServiceError("INFERENCE_FAILED", f"{name} failed; the service's log says why") from None
                except ServiceError as e:
                    logger.warning("request %s refused: %s %s", request_id, e.code, e)
                    reply = {"request_id": request_id, "ok": False, "error": {"code": e.code, "message": str(e)}}
                else:
                    seconds = time.monotonic() - started
                    logger.info("request %s answered in %.3f s", request_id, seconds)
                    reply = {"request_id": request_id, "ok": True, "result": result, "seconds": seconds}
                await websocket.send(pack(reply))


def serve(model: ModelAdapter, port: int) -> None:
    """Serve `model` on `port` in this process until a signal stops it, logging to stderr."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(ModelServer(model, port).run())
