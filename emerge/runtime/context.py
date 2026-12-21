"""`NodeContext` inside a node process: every call becomes a message to or from the bus.

Messages sent to the node queue up as they arrive, and the nodes connected to it are kept as the bus
last told (`Kind.PEERS`): at launch, and again whenever the graph or one of them changes. All waiting
happens on this process's event loop; one signal wakes every waiter whenever anything arrives, and
each waiter re-checks its own condition. A stop request wins over everything that is waiting: it
raises StopRequested at the next check.
"""

from __future__ import annotations

import asyncio
import json
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from emerge.config import WorkspaceConfig
from emerge.events import Event, EventType
from emerge.exceptions import NodeError, StopRequested
from emerge.graph.messages import NodeMessage, Peer, Ref, thaw
from emerge.graph.node import Node
from emerge.runtime.bus import NODE_EVENT_TYPES, Kind
from emerge.storage.artifacts import ensure_node_dir, ref_dir

if TYPE_CHECKING:
    from emerge.models.client import ModelClient
    from emerge.runtime.process import NodeLaunch

Send = Callable[[dict[str, Any]], None]

# What a `_wait` check finds.
_T = TypeVar("_T")

# What `iter_messages` waits for besides a message: nothing more can come and nothing is left.
_CLOSED = object()


class _Signal:
    """Wakes every current waiter at once; a waiter then re-checks its own condition."""

    def __init__(self) -> None:
        self._waiters: set[asyncio.Future[None]] = set()

    def notify(self) -> None:
        for waiter in self._waiters:
            if not waiter.done():
                waiter.set_result(None)
        self._waiters.clear()

    async def wait(self) -> None:
        waiter = asyncio.get_running_loop().create_future()
        self._waiters.add(waiter)
        try:
            await waiter
        finally:
            self._waiters.discard(waiter)


class _BusEmitter:
    """EventEmitter for code running inside the node, e.g. its model client or agent loop."""

    def __init__(self, send: Send) -> None:
        self._send = send

    async def emit(self, event: Event) -> None:
        self.emit_nowait(event)

    def emit_nowait(self, event: Event) -> None:
        self._send({"kind": Kind.EVENT, "event": event.to_dict()})

    def with_event_defaults(self, **_: Any) -> _BusEmitter:
        # The bus fills run, node, instance and acts_on_environment itself; there is nothing to default.
        return self


class RuntimeNodeContext:
    """The NodeContext a node's setup / run / teardown receive."""

    def __init__(self, launch: NodeLaunch, send: Send) -> None:
        self.node_id = launch.node_id
        self.instance_id = launch.instance_id
        self.run_id = launch.run_id
        self.session_dir = Path(launch.session_dir)
        config = WorkspaceConfig.model_validate(launch.config)
        config._workspace = Path(launch.workspace)
        self.config = config
        self.artifacts_dir = ensure_node_dir(self.session_dir, self.run_id, self.node_id, self.instance_id)
        self.instance_description = launch.description
        self.outcomes: tuple[str, ...] = ()
        self.emitter = _BusEmitter(send)
        self._send = send
        self._messages: deque[NodeMessage] = deque()
        self._peers = tuple(Peer.model_validate(peer) for peer in launch.peers)
        self._paused = launch.paused
        self._stop_requested = False
        self._signal = _Signal()
        self._requests: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._last_request = 0
        self._model_client: ModelClient | None = None

    def bind(self, cls: type[Node]) -> None:
        """Take the declarations of the node class once it is loaded."""
        self.outcomes = cls.outcomes

    @property
    def stop_requested(self) -> bool:
        return self._stop_requested

    # -- from the bus -------------------------------------------------------

    def receive(self, message: dict[str, Any]) -> None:
        """Called on this process's event loop for every dict the bus sends."""
        kind = message["kind"]
        if kind == Kind.REPLY:
            future = self._requests.pop(message["req"], None)
            if future is not None and not future.done():
                future.set_result(message)
        elif kind == Kind.MESSAGE:
            self._messages.append(NodeMessage.model_validate(message["message"]))
        elif kind == Kind.PEERS:
            self._peers = tuple(Peer.model_validate(peer) for peer in message["peers"])
        elif kind == Kind.CONTROL:
            op = message["op"]
            if op == "pause":
                self._paused = True
            elif op == "resume":
                self._paused = False
            elif op == "stop":
                self._stop_requested = True
        self._signal.notify()

    # -- the main agent -------------------------------------------------------

    async def report_to_main_agent(self, text: str) -> None:
        self._send({"kind": Kind.REPORT, "text": str(text)})

    async def emit_event(self, event: Event | dict[str, Any]) -> None:
        if isinstance(event, Event):
            if event.type not in NODE_EVENT_TYPES:
                raise NodeError(
                    f"a node cannot emit {event.type!r} events; use {EventType.NODE_CUSTOM!r} or the dedicated call"
                )
            event = Event(type=event.type, payload=_json_ready(event.payload, "event payload"))
        else:
            # A plain dict is the payload of a node.custom event, keys chosen by the node.
            event = Event(type=EventType.NODE_CUSTOM, payload=_json_ready(event, "event"))
        self._send({"kind": Kind.EVENT, "event": event.to_dict()})

    async def ask_main_agent(self, question: str) -> str:
        future = self._submit({"kind": Kind.ASK, "question": str(question)})
        reply = await self._wait(lambda: future.result() if future.done() else None, "an answer")
        return _unpack(reply)["answer"]

    # -- messages -------------------------------------------------------------

    async def take_messages(self) -> tuple[NodeMessage, ...]:
        messages = tuple(self._messages)
        self._messages.clear()
        return messages

    async def iter_messages(self) -> AsyncIterator[NodeMessage]:
        pending = self._messages

        def check() -> NodeMessage | object | None:
            if pending:
                return pending.popleft()
            return _CLOSED if all(peer.state == "ended" for peer in self._peers) else None

        while True:
            found = await self._wait(check, "a message")
            if found is _CLOSED:
                return
            assert isinstance(found, NodeMessage)
            yield found

    async def wait_for_message(self, timeout: float) -> bool:
        peers = self._peers
        try:
            return await asyncio.wait_for(
                self._wait(lambda: True if self._messages or self._peers != peers else None, "a message"), timeout
            )
        except TimeoutError:
            return False

    def peers(self) -> tuple[Peer, ...]:
        return self._peers

    async def send_message(
        self,
        to: str,
        *,
        text: str | None = None,
        data: Mapping[str, Any] | None = None,
        refs: Iterable[Ref] = (),
        tick: int | None = None,
    ) -> NodeMessage:
        if tick is not None and (isinstance(tick, bool) or not isinstance(tick, int) or tick < 0):
            raise NodeError(f"tick must be a non-negative integer, got {tick!r}")
        refs = tuple(refs)
        for ref in refs:
            if not isinstance(ref, Ref):
                raise NodeError(f"refs must be Ref objects, got {type(ref).__name__}")
            # A ref naming this node as its producer is its own content, so it must be this instance's.
            if ref.producer == self.node_id and ref.producer_instance != self.instance_id:
                raise NodeError(
                    f"ref {ref.folder}/{ref.key} names {self.node_id!r} as producer but not this instance "
                    f"({self.instance_id})"
                )
        result = await self._request(
            {
                "kind": Kind.SEND,
                "to": to,
                "text": text or "",
                "data": None if data is None else _json_ready(data, "data"),
                "refs": [ref.model_dump(mode="json") for ref in refs],
                "tick": tick,
            }
        )
        return NodeMessage.model_validate(result)

    # -- the rest -------------------------------------------------------------

    async def set_status_snapshot(self, data: Mapping[str, Any]) -> None:
        self._send({"kind": Kind.SNAPSHOT, "data": _json_ready(data, "status snapshot")})

    def ref_dir(self, ref: Ref) -> Path:
        return ref_dir(self.session_dir, self.run_id, ref)

    async def wait_for_run_permission(self) -> bool:
        while not self._stop_requested:
            if not self._paused:
                return True
            await self._signal.wait()
        return False

    def get_model_client(self) -> ModelClient:
        if self._model_client is None:
            # Imported here: the provider SDKs are heavy and most nodes never call a model.
            from emerge.models.factory import create_client

            self._model_client = create_client(self.config, callbacks=self.emitter, image_root=self.session_dir)
        return self._model_client

    async def aclose(self) -> None:
        if self._model_client is not None:
            await self._model_client.aclose()

    # -- plumbing -----------------------------------------------------------

    async def _wait(self, check: Callable[[], _T | None], what: str) -> _T:
        while True:
            if self._stop_requested:
                raise StopRequested(f"stop requested while waiting for {what}")
            found = check()
            if found is not None:
                return found
            await self._signal.wait()

    def _submit(self, message: dict[str, Any]) -> asyncio.Future[dict[str, Any]]:
        self._last_request += 1
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._requests[self._last_request] = future
        self._send({**message, "req": self._last_request})
        return future

    async def _request(self, message: dict[str, Any]) -> Any:
        return _unpack(await self._submit(message))


def _unpack(reply: dict[str, Any]) -> Any:
    if reply["ok"]:
        return reply["result"]
    if reply["stop"]:
        raise StopRequested(reply["error"])
    raise NodeError(reply["error"])


def _json_ready(value: Any, what: str) -> Any:
    plain = thaw(value)
    try:
        json.dumps(plain)
    except (TypeError, ValueError) as e:
        raise NodeError(f"{what} must be JSON-serializable: {e}") from None
    return plain
