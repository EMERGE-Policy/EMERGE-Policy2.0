"""The storage interface: what is saved, and the shapes it comes back in.

One storage is one conversation's database, kept in the conversation's own folder
(`sessions/<session_id>/.emerge/state.db`): the session, its messages, its runs and their state.
Nothing in it belongs to another conversation.

Storage decides where things go and how they are read back; when a write happens belongs to the
runtime and the main agent. Everything here is a coroutine, because the one implementation talks to
SQLite through aiosqlite and the callers are already async.

The rule the interface is built around: the conversation is append-only. A row is written when
one message is complete and never rewritten. Compaction appends the conversation as it rewrote it,
and marks the rows before it; a turn cancelled inside the session marks its rows discarded.
Neither deletes anything.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from emerge.graph.graph import Graph
from emerge.graph.messages import NodeMessage
from emerge.models.types import Message, Usage

SessionStatus = Literal["idle", "turn_open"]
RunStatus = Literal["running", "idle", "paused", "closed", "finished", "stopped"]
NodeStateName = Literal[
    "pending", "starting", "running", "paused", "stopping", "finished", "failed", "stopped", "skipped"
]
AskStatus = Literal["pending", "answered", "void"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SessionRecord(_Model):
    id: str
    title: str = ""
    status: SessionStatus = "idle"
    # The preamble the session sends (the system text, then the global memory: agent/context.py), built
    # when it started and replaced when compaction rewrites the prefix. Reopening reuses it as it is: the
    # workspace may have changed while it was closed, and building it again would break the prefix that
    # native items (Anthropic thinking) were signed against.
    preamble: tuple[Message, ...] | None = None
    current_run_id: str | None = None
    intent_count: int = Field(default=0, ge=0)
    usage: Usage = Usage()
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: float
    updated_at: float


class StoredMessage(_Model):
    """One row of the conversation. `seq` orders the messages."""

    seq: int = Field(ge=1)
    turn: int = Field(ge=0)
    message: Message
    # The turn that replaced earlier turns with a summary.
    summary: bool = False
    created_at: float


class PendingInput(_Model):
    seq: int = Field(ge=1)
    message: Message
    received_at: float


class RunRecord(_Model):
    id: str
    status: RunStatus = "running"
    # The timeline number most recently handed out; see `Storage.next_content_time`.
    content_time: int = Field(default=0, ge=0)
    # Digest of the `graph.json` the runtime last wrote for this run.
    graph_file_digest: str | None = None
    # The whole run is paused: nodes started meanwhile start paused. Kept apart from `status`, which
    # turns `closed` when the session closes, so a reopened run comes back paused.
    paused: bool = False
    started_at: float
    finished_at: float | None = None


class NodeState(_Model):
    """One node instance's lifecycle, kept per instance so a replaced node's record survives."""

    run_id: str
    node_id: str
    instance_id: str
    state: NodeStateName
    # The outcome the node returned, if it declared one; a node that ended without one has none.
    outcome: str | None = None
    reason: str = ""
    error: str | None = None
    updated_at: float


class QueuedNodeMessage(_Model):
    """A message for a node instance that had not started when it was sent, from the main agent or from
    a node connected to it."""

    run_id: str
    node_id: str
    instance_id: str
    # NodeMessage.seq, numbered per instance.
    seq: int = Field(ge=1)
    message: NodeMessage
    delivered: bool = False
    queued_at: float
    delivered_at: float | None = None


class AskRecord(_Model):
    id: str
    run_id: str
    node_id: str
    instance_id: str
    question: str
    status: AskStatus = "pending"
    answer: str = ""
    created_at: float
    answered_at: float | None = None


class RunState(_Model):
    """Everything needed to continue a run after the session that started it was closed."""

    run: RunRecord
    graph: Graph | None = None
    node_states: tuple[NodeState, ...] = ()
    pending_asks: tuple[AskRecord, ...] = ()
    # Messages still waiting for their instance to start, by instance and seq.
    queued_messages: tuple[QueuedNodeMessage, ...] = ()


class SessionSummary(_Model):
    """A conversation as a list of conversations shows it, read without opening its storage."""

    session: SessionRecord
    # Oldest first.
    runs: tuple[RunRecord, ...] = ()


class Storage(ABC):
    """One conversation: its session record, its messages, and its runs.

    Nothing here enforces order: the callers know which write belongs to which moment.
    """

    # The conversation's folder; the database lives under it.
    session_dir: Path

    # -- the session --------------------------------------------------------

    @abstractmethod
    async def create_session(
        self,
        session_id: str,
        *,
        title: str = "",
        metadata: Mapping[str, Any] | None = None,
    ) -> SessionRecord:
        """Write the session record of a new storage. A storage holds one; a second is refused."""

    @abstractmethod
    async def get_session(self) -> SessionRecord | None:
        """The session record, None before `create_session`."""

    @abstractmethod
    async def update_session(
        self,
        *,
        title: str | None = None,
        status: SessionStatus | None = None,
        current_run_id: str | None = None,
        clear_current_run: bool = False,
        intent_count: int | None = None,
        usage: Usage | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> SessionRecord:
        """Change the fields given and stamp `updated_at`; `None` leaves a field alone.

        `None` cannot mean "clear" here, so the current run is cleared with `clear_current_run`.
        """

    @abstractmethod
    async def set_preamble(self, preamble: Sequence[Message]) -> SessionRecord:
        """Replace the preamble the session sends: when it starts, and on compaction, not on reopen."""

    # -- conversation -------------------------------------------------------

    @abstractmethod
    async def append_message(self, turn: int, message: Message, *, summary: bool = False) -> StoredMessage: ...

    @abstractmethod
    async def rewrite_messages(self, rows: Sequence[tuple[int, Message, bool]]) -> tuple[StoredMessage, ...]:
        """Append the conversation as compaction rewrote it and retire what it replaces, in one transaction.

        Every readable row is marked compacted; `rows` is the whole conversation from now on, in order, each
        message with its turn and whether it is a summary. Returns the appended rows.
        """

    @abstractmethod
    async def discard_turn(self, turn: int) -> int:
        """Mark one turn's rows discarded and return how many. The rows stay in the database."""

    @abstractmethod
    async def load_messages(self) -> tuple[StoredMessage, ...]:
        """The conversation from the latest summary onward, in sequence order.

        Without a summary, the whole conversation. Rows marked compacted or discarded are not
        returned.
        """

    # -- queued user messages -----------------------------------------------

    @abstractmethod
    async def add_pending_input(self, message: Message) -> PendingInput: ...

    @abstractmethod
    async def pending_inputs(self) -> tuple[PendingInput, ...]:
        """Oldest first."""

    @abstractmethod
    async def remove_pending_input(self, seq: int) -> None:
        """Delete one queued message, by the `seq` it was given; called once it reached the agent."""

    # -- runs ---------------------------------------------------------------

    @abstractmethod
    async def create_run(self, *, graph_file_digest: str | None = None) -> RunRecord:
        """A new run, which becomes the session's current run."""

    @abstractmethod
    async def set_run_status(
        self, run_id: str, status: RunStatus, *, finished_at: float | None = None
    ) -> RunRecord: ...

    @abstractmethod
    async def get_run(self, run_id: str) -> RunRecord | None: ...

    @abstractmethod
    async def runs(self) -> tuple[RunRecord, ...]:
        """Every run of the session, oldest first."""

    @abstractmethod
    async def set_graph_file_digest(self, run_id: str, digest: str) -> RunRecord:
        """Record the digest of the `graph.json` last written for this run."""

    @abstractmethod
    async def set_run_paused(self, run_id: str, paused: bool) -> RunRecord:
        """Record whether the whole run is paused."""

    # -- graph --------------------------------------------------------------

    @abstractmethod
    async def save_graph(self, run_id: str, graph: Graph) -> None:
        """Overwrite the run's graph. Only the current version is kept; older ones are in the trace."""

    @abstractmethod
    async def load_graph(self, run_id: str) -> Graph | None: ...

    # -- nodes --------------------------------------------------------------

    @abstractmethod
    async def set_node_state(
        self,
        run_id: str,
        node_id: str,
        instance_id: str,
        state: NodeStateName,
        *,
        outcome: str | None = None,
        reason: str = "",
        error: str | None = None,
    ) -> NodeState: ...

    @abstractmethod
    async def node_states(self, run_id: str) -> tuple[NodeState, ...]: ...

    @abstractmethod
    async def set_node_snapshot(self, run_id: str, node_id: str, instance_id: str, data: Any) -> None:
        """Overwrite the node's status snapshot; only the newest one is kept."""

    @abstractmethod
    async def node_snapshot(self, run_id: str, node_id: str, instance_id: str) -> Any | None: ...

    # -- messages to nodes not started yet ----------------------------------------

    @abstractmethod
    async def queue_node_message(
        self, run_id: str, node_id: str, instance_id: str, message: NodeMessage
    ) -> QueuedNodeMessage:
        """Keep a message for an instance that has not started; `message.seq` is its number."""

    @abstractmethod
    async def queued_node_messages(
        self, run_id: str, *, instance_id: str | None = None, include_delivered: bool = False
    ) -> tuple[QueuedNodeMessage, ...]:
        """Queued messages of the run, or of one instance, by instance and seq."""

    @abstractmethod
    async def mark_node_messages_delivered(self, run_id: str, instance_id: str) -> int:
        """Mark every undelivered message of the instance delivered; returns how many."""

    # -- asks ---------------------------------------------------------------

    @abstractmethod
    async def add_ask(self, run_id: str, node_id: str, instance_id: str, question: str) -> AskRecord: ...

    @abstractmethod
    async def answer_ask(self, ask_id: str, answer: str) -> AskRecord: ...

    @abstractmethod
    async def void_ask(self, ask_id: str) -> AskRecord: ...

    @abstractmethod
    async def pending_asks(self, run_id: str) -> tuple[AskRecord, ...]: ...

    # -- timeline -----------------------------------------------------------

    @abstractmethod
    async def next_content_time(self, run_id: str) -> int:
        """Hand out the run's next timeline number, in the transaction that uses it.

        Stored per run rather than read back as a maximum: stamped values that never reach the
        database would be missed, and a number handed out twice would make two different moments
        look like one.
        """

    # -- resuming -----------------------------------------------------------

    @abstractmethod
    async def load_run_state(self, run_id: str) -> RunState | None:
        """Everything needed to continue a run: graph, node states, asks, and the messages still queued
        for instances that have not started."""

    @abstractmethod
    async def aclose(self) -> None: ...


async def open_storage(session_dir: Path | str) -> Storage:
    """Open or create the database of the conversation in `session_dir` and return the one implementation."""
    from emerge.storage.sqlite import SqliteStorage

    return await SqliteStorage.open(Path(session_dir))


async def read_session(session_dir: Path | str) -> SessionSummary | None:
    """The conversation in `session_dir`, read without opening it for writing; None if there is none."""
    from emerge.storage.sqlite import read_session_summary

    return await read_session_summary(Path(session_dir))
