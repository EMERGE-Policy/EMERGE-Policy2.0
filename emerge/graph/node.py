"""The node base class and the interface a node sees at run time.

A node declares its outcomes, the requests it takes and its lifecycle in code; the graph only ever stores
its registered name. `NodeContext` is the whole surface an implementation gets: the runtime provides it
in the node process (phase 6), the graph only fixes its shape here.

A node talks with the rest of the run through messages, each addressed to one node: the main agent can
send any node one, and two connected nodes (`Connection`) can send each other messages, both ways, and
nobody else. Every message sent to a node waits in one queue for the node to take it, and one sent
before the node started waits for it to start.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Iterable, Mapping
from typing import TYPE_CHECKING, Any, ClassVar, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from emerge.exceptions import NodeError
from emerge.graph.edge import ANY_OUTCOME
from emerge.graph.messages import NAME_PATTERN, NodeMessage, ObservationTick, Peer, Ref

if TYPE_CHECKING:
    from pathlib import Path

    from emerge.callbacks import EventEmitter
    from emerge.config import WorkspaceConfig
    from emerge.events import Event
    from emerge.models.client import ModelClient

_NAME_RE = re.compile(NAME_PATTERN)

# The id the main agent goes by wherever a node id is expected: the robot names it as the holder of an
# arm it holds, as it names a node by its id. No node may take it (graph/validation.py).
MAIN_AGENT_ID = "main_agent"


class Outcome(BaseModel):
    """How a node finished: what it returned from `run()`, and one line saying why.

    The name must be one the node type declared in `Node.outcomes`. A node that returns None, or a
    name it never declared, has ended without an outcome: the runtime records that it ended, and
    no start edge can fire from it.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(pattern=NAME_PATTERN)
    reason: str = ""

    def __init__(self, name: str | None = None, reason: str | None = None, /, **data: Any) -> None:
        # Positional too, so a node can end with `return Outcome("success", "cup placed")`. Pydantic
        # validates through this method with keyword data, which passes through untouched; a field
        # given both ways is a TypeError, as for any other call.
        positional = {"name": name, "reason": reason}
        super().__init__(**{key: value for key, value in positional.items() if value is not None}, **data)


@runtime_checkable
class NodeContext(Protocol):
    """What a node may call. Signatures are fixed here; the implementation lands in runtime/.

    Anything that sends or receives a message is a coroutine, so a node only has to remember one
    rule: communication is awaited. `await` means the message was delivered or queued for its
    receiver, not that the receiver has read it; messages from one node are stamped in call order.
    """

    node_id: str
    # This process's incarnation of `node_id`; a replacement runs under a new one. Execution stamps
    # it on every message, reference and event the node produces.
    instance_id: str
    run_id: str
    # The folder of the conversation the run belongs to, sessions/<session_id>/: everything the run
    # produces lives under it.
    session_dir: Path
    config: WorkspaceConfig
    # <session_dir>/runs/<run_id>/nodes/<node_id>/<instance_id>/
    artifacts_dir: Path
    # The one line the main agent wrote about this instance when it placed it.
    instance_description: str
    # The outcomes this node's type declared; the node cannot change them.
    outcomes: tuple[str, ...]
    # Where the events of what runs inside the node go, an agent loop's for one
    # (`AgentLoop(callbacks=ctx.emitter)`): to the main process, stamped with the run, the node and the instance.
    emitter: EventEmitter

    async def report_to_main_agent(self, text: str) -> None:
        """Send a progress note to the main agent. A note does not wake it: it reads the note at its next turn."""
        ...

    async def emit_event(self, event: Event | dict[str, Any]) -> None:
        """Push a custom event (progress notes and the like) to the main process."""
        ...

    async def ask_main_agent(self, question: str) -> str:
        """Ask the main agent a question and wait for its answer."""
        ...

    # Messages sent to this instance, by the main agent and by the nodes connected to it, wait in one
    # queue, oldest first; the two calls below take from it, each message once. Delivery only: reading
    # them, and acting on them, is the node's call.

    async def take_messages(self) -> tuple[NodeMessage, ...]:
        """The messages sent to this node and not taken yet, oldest first; empty when there are none.

        Does not wait for new ones, so a node can check at its own boundaries, e.g. in an agent
        loop's boundary hook.
        """
        ...

    def iter_messages(self) -> AsyncIterator[NodeMessage]:
        """Every message sent to this node and not taken yet, oldest first, as it comes.

        Ends normally once every node connected to it has ended and no message is left: a node working
        for others stops with them. Raises StopRequested when a stop is requested while blocked.
        """
        ...

    async def wait_for_message(self, timeout: float) -> bool:
        """Wait, `timeout` seconds at most, until a message is waiting to be taken or the nodes connected to this
        one change (one starts or ends), without taking anything. True when one of them happened, False when the
        time ran out. Raises StopRequested when a stop is requested while waiting.
        """
        ...

    def peers(self) -> tuple[Peer, ...]:
        """The nodes connected to this one now, in the order they were connected; kept current as the
        graph changes and as they start and end."""
        ...

    async def send_message(
        self,
        to: str,
        *,
        text: str | None = None,
        data: Mapping[str, Any] | None = None,
        refs: Iterable[Ref] = (),
        tick: ObservationTick | None = None,
    ) -> NodeMessage:
        """Send a message to `to`, a node connected to this one, and return it as stamped.

        `tick` names the source observation when the message is about a known simulation snapshot.
        One sent to a node that has not started waits for it, and reaches it first thing once it runs:
        what a node hands on to the one that carries on after it. Raises NodeError when `to` is not
        connected to this node, has ended, or takes requests (`Node.Request`) and `data` is not one.
        An invalid `tick` also raises NodeError.
        """
        ...

    async def set_status_snapshot(self, data: Mapping[str, Any]) -> None:
        """Replace this node's small "what I am doing now" structure; only the latest one is kept.

        Nothing is pushed to anyone: the main agent reads it when it looks at the node.
        """
        ...

    def ref_dir(self, ref: Ref) -> Path:
        """The directory holding the content `ref` points at.

        It is <session_dir>/runs/<run_id>/nodes/<producer>/<producer_instance>/<folder>/<key>/; whether
        it holds one file or many is the node's choice. A node builds a ref for content it is about to
        write from its own id, `instance_id`, and a folder and key of its choosing, then asks for the
        directory instead of assembling a path itself.
        """
        ...

    async def wait_for_run_permission(self) -> bool:
        """Cooperative checkpoint: blocks while paused, returns False when a stop is requested.

        An instance started while paused (its whole run is paused, say) blocks here from the first
        call. Once a stop has been requested the instance ends as stopped however `run()` finishes: an
        outcome returned after that is only logged, never recorded, and fires no start edge.
        """
        ...

    def get_model_client(self) -> ModelClient:
        """Create the model client on first use; nodes that never call a model pay nothing."""
        ...


class Node:
    """Subclass this and declare outcomes and lifecycle, and the requests it takes if any.

    `run()` returning means the node is done; looping inside it means it keeps running. There is no
    separate mode field for the two. The constructor is for cheap assignment only: I/O belongs in
    `setup()`.

    What the node logs (`logging`) and prints goes into its log, next to what it received and sent: the
    user reads it in the interface's view of the node, and in node.log in its artifacts directory.
    """

    name: str = ""
    description: str = ""
    acts_on_environment: bool = False
    # How this kind of node can finish, e.g. ("success", "failure", "unclear"). Every registered
    # type declares its own; the base class only leaves the slot. A node ends with `run()` returning
    # one of these, and start edges elsewhere can ask for a specific one.
    outcomes: tuple[str, ...] = ()
    # Live sources the node reads directly (files written outside the framework): name -> note.
    # Declared so the graph is not blind to what a node reads; they take no part in scheduling.
    reads: tuple[tuple[str, str], ...] = ()
    Params: ClassVar[type[BaseModel] | None] = None
    # What a node of this type takes from the nodes connected to it: every message sent to one carries
    # one of these as its `data`, and the main agent sends it none. The model's description says what
    # the node does with a request and what it sends back, and its fields' descriptions what each one
    # is: the nodes connected to it read both. None: it takes no requests, and messages to it are free.
    Request: ClassVar[type[BaseModel] | None] = None

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        # Declarations are checked as soon as the class exists, so a mistake is reported where it is
        # made. An empty `name` or `outcomes` passes here, for a shared base class that is never
        # placed in a graph; registration refuses both.
        cls.reads = tuple(cls.reads)
        cls.outcomes = _checked_outcomes(cls)
        _require_unique(cls.name, "read", [name for name, _ in cls.reads])

    def __init__(self, params: BaseModel | None = None) -> None:
        self.params = params

    async def setup(self, ctx: NodeContext) -> None:
        pass

    async def run(self, ctx: NodeContext) -> Outcome | None:
        raise NotImplementedError

    async def teardown(self, ctx: NodeContext) -> None:
        pass

    def __repr__(self) -> str:
        return f"Node({self.name!r})"


def _checked_outcomes(cls: type[Node]) -> tuple[str, ...]:
    # ("done") without the comma is a string, and would pass as four one-letter outcomes.
    if isinstance(cls.outcomes, str):
        raise NodeError(f"node {cls.name!r}: outcomes must be a tuple of names, e.g. ({cls.outcomes!r},)")
    outcomes = tuple(cls.outcomes)
    _require_unique(cls.name, "outcome", list(outcomes))
    for outcome in outcomes:
        if not isinstance(outcome, str) or not _NAME_RE.match(outcome):
            raise NodeError(f"node {cls.name!r}: outcome {outcome!r} is not a valid name")
        if outcome == ANY_OUTCOME:
            raise NodeError(f"node {cls.name!r}: {ANY_OUTCOME!r} means any outcome in a graph file and cannot be declared")
    return outcomes


def _require_unique(node_name: str, kind: str, names: list[str]) -> None:
    seen: set[str] = set()
    for name in names:
        if name in seen:
            raise NodeError(f"node {node_name!r}: duplicate {kind} name {name!r}")
        seen.add(name)
