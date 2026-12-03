"""What a model service and its clients say to each other: who a service is, requests, replies and errors.

A service listens on one port of this machine. Over HTTP it answers `GET /healthz` with its description; over a
websocket on the same port it serves requests. Every websocket message is msgpack, numpy arrays included (their
dtype and shape kept); a connection carries one request at a time.

    description   {"protocol_version", "service", "input_schema", "output_schema", "model_id", "instance_id",
                   "state", "detail"}: what the service is (`ServiceDescriptor`), the weights it loaded, which
                   start of it this is, and how it stands now (`ServiceState`). /healthz sends it with
                   {"schema": HEALTH_SCHEMA}, status 200 when ready and 503 otherwise; a websocket gets it as its
                   first message, with {"type": "metadata"}
    request       {"request_id", "protocol_version", "input_schema", "payload"}
    reply         {"request_id", "ok": true, "result", "seconds"}, or {"request_id", "ok": false,
                   "error": {"code", "message"}}

The schemas name the payload's and the result's format, which each service's module describes
(`sam3_server`, `graspnet_server`); a client checks them, with the service's name and the protocol version, before
it sends anything. This module holds what both ends share: the names, the types and the encoding; the server
(server.py) writes descriptions and replies, the client (client.py) reads them.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Literal

import msgpack
import numpy as np

PROTOCOL_VERSION = 1
HEALTH_PATH = "/healthz"
HEALTH_SCHEMA = "emerge.model-health.v1"
# The largest message either end accepts, in bytes.
MAX_MESSAGE_BYTES = 256 * 1024 * 1024

# How a service stands: loading its model, serving, unable to serve, or stopping.
ServiceState = Literal["starting", "ready", "failed", "draining"]

# What went wrong with a request:
#   UNAVAILABLE       nothing answers at the service's port, or the connection broke
#   NOT_READY         the service is up but not serving yet (loading), or no longer (failed, stopping)
#   MISMATCH          what answers is another service, or speaks another format or protocol version
#   INVALID_REQUEST   the request or its payload is not what the service takes
#   INFERENCE_FAILED  the model raised; the service's log says why
#   TIMEOUT           no reply within the client's time; the service may still be computing
ErrorCode = Literal["UNAVAILABLE", "NOT_READY", "MISMATCH", "INVALID_REQUEST", "INFERENCE_FAILED", "TIMEOUT"]


class ServiceError(Exception):
    """A request a service could not answer, on either end: `code` says what kind of failure it was."""

    def __init__(self, code: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class ServiceDescriptor:
    """What a service is: its name, and the formats of what it takes and gives back."""

    service: str
    input_schema: str
    output_schema: str


def pack(value: dict[str, Any]) -> bytes:
    """One message, numpy arrays and scalars included."""
    return msgpack.packb(value, default=_encode, use_bin_type=True)


def unpack(message: bytes | str) -> Any:
    """What `pack` made. Arrays come back read-only. Raises ValueError for anything else: text, a message over the
    limit, an array whose shape and buffer disagree."""
    if not isinstance(message, bytes) or len(message) > MAX_MESSAGE_BYTES:
        raise ValueError("a message must be msgpack bytes within the size limit")
    try:
        return msgpack.unpackb(message, object_hook=_decode, raw=False)
    except (TypeError, msgpack.UnpackException) as e:
        raise ValueError(f"unreadable message: {e}") from None


def _encode(value: Any) -> Any:
    if isinstance(value, np.ndarray):
        array = np.ascontiguousarray(value)
        dtype = _dtype(array.dtype).str
        return {b"__ndarray__": True, b"data": array.tobytes(), b"dtype": dtype, b"shape": array.shape}
    if isinstance(value, np.generic):
        return value.item()
    raise TypeError(f"cannot send a {type(value).__name__}")


def _decode(value: dict[Any, Any]) -> Any:
    if b"__ndarray__" not in value:
        return value
    dtype, shape, data = _dtype(value[b"dtype"]), value[b"shape"], value[b"data"]
    if not isinstance(shape, list | tuple) or any(type(size) is not int or size < 0 for size in shape):
        raise ValueError(f"bad array shape {shape!r}")
    if math.prod(shape) * dtype.itemsize != len(data):
        raise ValueError(f"an array of shape {shape} and dtype {dtype} does not take {len(data)} bytes")
    return np.frombuffer(data, dtype=dtype).reshape(shape)


def _dtype(value: Any) -> np.dtype[Any]:
    # Plain numbers, booleans and strings only: an object array would carry pickled code.
    dtype = np.dtype(value)
    if dtype.kind not in "biufSU" or dtype.itemsize == 0:
        raise ValueError(f"arrays of {dtype} cannot be sent")
    return dtype
