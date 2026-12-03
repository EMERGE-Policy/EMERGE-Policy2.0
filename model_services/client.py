"""`ModelClient`: a node's connection to one model service.

The service is found by name: config.json gives its port on this machine. The connection is opened on the first
request and kept for the next ones; before anything is sent the client checks, from the service's first message,
that it is the service, the formats and the protocol version it expects, and that it is ready. A connection that
broke, or a request that ran out of time, is closed and opened again on the next request, so a service restarted
meanwhile is picked up. Sent requests are never repeated.

    client = ModelClient(sam3_server.DESCRIPTOR)
    result = await client.infer({"image": rgb, "prompt": "white bottle"})
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import uuid4

import websockets
from websockets.exceptions import ConnectionClosed
from websockets.legacy.client import WebSocketClientProtocol

from model_services.config import HOST, read_config
from model_services.protocol import MAX_MESSAGE_BYTES, PROTOCOL_VERSION, ServiceDescriptor, ServiceError, pack, unpack


class ModelClient:
    """The service `descriptor` names, asked from this process; a request may take up to `timeout` seconds."""

    def __init__(self, descriptor: ServiceDescriptor, timeout: float = 60.0) -> None:
        self.descriptor = descriptor
        self.timeout = timeout
        self.url = f"ws://{HOST}:{read_config().services[descriptor.service].port}"
        self._connection: WebSocketClientProtocol | None = None

    async def infer(self, payload: dict[str, Any]) -> dict[str, Any]:
        """The service's result for `payload`, in the formats its module describes.

        Raises ServiceError: UNAVAILABLE when nothing answers at the service's port or the connection broke,
        NOT_READY while it is loading or after it failed to, MISMATCH when another service, format or protocol
        version answers, TIMEOUT after `timeout` seconds without a reply, and the service's own code for a request
        it refused or failed on.
        """
        name = self.descriptor.service
        try:
            async with asyncio.timeout(self.timeout):
                if self._connection is None:
                    connection = await websockets.connect(self.url, compression=None, max_size=MAX_MESSAGE_BYTES)
                    try:
                        found = unpack(await connection.recv())
                    except ValueError:
                        found = {}
                    expected = {
                        "protocol_version": PROTOCOL_VERSION,
                        "service": name,
                        "input_schema": self.descriptor.input_schema,
                        "output_schema": self.descriptor.output_schema,
                    }
                    if any(found.get(key) != value for key, value in expected.items()):
                        await connection.close()
                        raise ServiceError("MISMATCH", f"{self.url} is not {name} as this client speaks to it: {found}")
                    if found["state"] != "ready":
                        await connection.close()
                        why = f": {found['detail']}" if found["detail"] else ""
                        raise ServiceError("NOT_READY", f"{name} is {found['state']}{why}")
                    self._connection = connection
                await self._connection.send(pack({
                    "request_id": uuid4().hex,
                    "protocol_version": PROTOCOL_VERSION,
                    "input_schema": self.descriptor.input_schema,
                    "payload": payload,
                }))
                reply = unpack(await self._connection.recv())
        except TimeoutError:
            await self.close()
            raise ServiceError("TIMEOUT", f"{name} gave no reply within {self.timeout} s") from None
        except ConnectionClosed:
            self._connection = None
            raise ServiceError("UNAVAILABLE", f"{name} closed the connection") from None
        except OSError as e:
            raise ServiceError(
                "UNAVAILABLE", f"nothing answers at {self.url} ({e.strerror or e}); the model services are not running"
            ) from None
        if not reply["ok"]:
            raise ServiceError(reply["error"]["code"], reply["error"]["message"])
        return reply["result"]

    async def close(self) -> None:
        """Close the connection, if one is open; the next request opens another."""
        connection, self._connection = self._connection, None
        if connection is not None:
            await connection.close()
