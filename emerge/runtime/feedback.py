"""What the nodes and the run tell the main agent, and the run summary it reads each turn.

`FeedbackHandler` is a callback handler: it watches the run's events and hands the main agent
`Feedback` items through an injected callback, without importing the agent. It decides which items
wake the main agent and which wait for its next turn (agent/inbox.py); what a node reports is the
node author's.

| event                  | item           | wakes the main agent                                     |
|------------------------|----------------|----------------------------------------------------------|
| a node ended           | `node_ended`   | only while another node is starting, running or paused   |
| a node can never start | `node_skipped` | no                                                       |
| the graph went idle    | `graph_idle`   | yes                                                      |
| a node reported        | `report`       | no; every report is passed on word for word              |
| a node asked           | `ask`          | no: the question is answered on the side                 |

A node that ends while no other node runs wakes nobody: right after it, either the graph goes idle,
which wakes the main agent with the end, the nodes it left unable to start and the idle together,
or start edges launch the nodes that waited for it, the graph going on as drawn. Nodes' other state
changes (starting, running, paused, stopping) are not items at all: the summary shows each node's
state. Messages between nodes and custom events are for the interface and outside subscribers.

`summary()` is the short view the main agent's context gets: each node's state and the latest
notable events, cut to a length limit. A node's question appears nowhere in it: neither a question
nor its answer enters the main agent's conversation.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal

from emerge.callbacks import CallbackHandler
from emerge.events import Event, EventType
from emerge.runtime.run import RUN_IDLE, RUN_STATUS
from emerge.runtime.state import TERMINAL_STATES, LifecycleState, NodeRuntimeState

FeedbackKind = Literal["node_ended", "node_skipped", "graph_idle", "report", "ask"]

# A node in one of these is still at work, so the graph will not go idle soon: another node ending meanwhile
# wakes the main agent. A stopping node is about to end and does not count.
_LIVE = frozenset({LifecycleState.STARTING, LifecycleState.RUNNING, LifecycleState.PAUSED})
# How many notable events the summary keeps, and how long it may be.
_RECENT = 20
_SUMMARY_CHARS = 4000


@dataclass(frozen=True, slots=True)
class Feedback:
    """One item for the main agent."""

    run_id: str
    kind: FeedbackKind
    # One or a few lines, ready for the main agent's context; for an `ask`, the question.
    text: str
    # Whether the main agent is woken for it; the others wait for its next turn.
    wakes: bool = False
    node_id: str | None = None
    # The question's id, for an `ask`.
    ask_id: str | None = None


@dataclass(frozen=True, slots=True)
class _NodeView:
    state: LifecycleState
    outcome: str | None = None
    reason: str = ""
    error: str | None = None


@dataclass(slots=True)
class _RunView:
    status: str = "running"
    nodes: dict[str, _NodeView] = field(default_factory=dict)
    recent: deque[str] = field(default_factory=lambda: deque(maxlen=_RECENT))


class FeedbackHandler(CallbackHandler):
    """Routes run events to the main agent and keeps each run's summary.

    Without `deliver`, nothing is handed out; the summaries are kept all the same.
    """

    event_types = frozenset(
        {EventType.NODE_STATE, EventType.NODE_REPORT, EventType.NODE_ASK, EventType.GRAPH_PATCHED, RUN_STATUS, RUN_IDLE}
    )

    def __init__(self, deliver: Callable[[Feedback], None] | None = None) -> None:
        self._deliver = deliver
        self._runs: dict[str, _RunView] = {}

    # -- set up -------------------------------------------------------------

    def seed(self, run_id: str, *, status: str, nodes: Mapping[str, NodeRuntimeState]) -> None:
        """What the run looks like before any event, e.g. a run carried on after its session reopened.

        `nodes`: node id -> the record of its current instance.
        """
        view = self._runs.setdefault(run_id, _RunView())
        view.status = status
        for node_id, record in nodes.items():
            view.nodes[node_id] = _NodeView(record.state, record.outcome, record.reason, record.error)

    def forget(self, run_id: str) -> None:
        self._runs.pop(run_id, None)

    # -- events -------------------------------------------------------------

    async def on_event(self, event: Event) -> None:
        # Every event of the types above is a run's.
        assert event.run_id is not None
        run_id, node_id, payload = event.run_id, event.node_id, event.payload
        view = self._runs.setdefault(run_id, _RunView())
        if event.type == RUN_STATUS:
            view.status = str(payload["status"])
        elif event.type == EventType.GRAPH_PATCHED:
            view.recent.append(f"graph changed: version {payload['previous_version']} -> {payload['version']}")
        elif event.type == RUN_IDLE:
            view.recent.append("graph idle: every node has ended")
            text = (
                f"the graph is idle: every node has ended (graph version {payload['graph_version']}); "
                "add nodes to go on or end the run"
            )
            self._send(Feedback(run_id, "graph_idle", text, wakes=True))
        else:
            # The rest are a node's own, and name it.
            assert node_id is not None
            if event.type == EventType.NODE_STATE:
                self._on_state(view, event, run_id, node_id)
            elif event.type == EventType.NODE_REPORT:
                self._send(Feedback(run_id, "report", f"{node_id} reports: {payload['text']}", node_id=node_id))
            else:
                self._send(Feedback(run_id, "ask", payload["question"], node_id=node_id, ask_id=payload["ask_id"]))

    def _on_state(self, view: _RunView, event: Event, run_id: str, node_id: str) -> None:
        payload = event.payload
        node = view.nodes[node_id] = _NodeView(
            LifecycleState(payload["state"]), payload["outcome"], payload["reason"], payload["error"]
        )
        if node.state is LifecycleState.SKIPPED:
            text = f"{node_id} can never start: none of its start edges can fire any more (skipped)"
            view.recent.append(text)
            self._send(Feedback(run_id, "node_skipped", text, node_id=node_id))
        elif node.state in TERMINAL_STATES:
            text = _ended_text(node_id, node, bool(event.acts_on_environment))
            view.recent.append(text)
            wakes = any(other.state in _LIVE for other in view.nodes.values())
            self._send(Feedback(run_id, "node_ended", text, wakes=wakes, node_id=node_id))

    def _send(self, item: Feedback) -> None:
        if self._deliver is not None:
            self._deliver(item)

    # -- summary ------------------------------------------------------------

    def summary(self, run_id: str) -> str:
        """Node states and the latest notable events, cut to the length limit."""
        view = self._runs.get(run_id) or _RunView()
        ended = {node_id: node for node_id, node in view.nodes.items() if node.state in TERMINAL_STATES}
        lines = [f"run {run_id}: {view.status}"]
        if view.nodes:
            lines.append("nodes:")
        lines += [f"  {node_id}: {node.state}" for node_id, node in view.nodes.items() if node_id not in ended]
        lines += [f"  {_ended_text(node_id, node, False)}" for node_id, node in ended.items()]
        if view.recent:
            lines.append("recent:")
            lines += [f"  {line}" for line in view.recent]
        return _fit(lines, _SUMMARY_CHARS)


def _ended_text(node_id: str, node: _NodeView, acts_on_environment: bool) -> str:
    mark = " [acts on environment]" if acts_on_environment else ""
    if node.state is LifecycleState.FINISHED:
        reason = f" ({node.reason})" if node.reason else ""
        return f"{node_id}{mark} finished: {node.outcome}{reason}"
    if node.state is LifecycleState.SKIPPED:
        return f"{node_id}: skipped"
    error = f": {node.error}" if node.error else ""
    return f"{node_id}{mark} {node.state}{error}"


def _fit(lines: list[str], limit: int) -> str:
    text = "\n".join(lines)
    if len(text) <= limit:
        return text
    kept: list[str] = []
    used = 0
    for index, line in enumerate(lines):
        tail = f"... {len(lines) - index} more line(s) left out"
        if used + len(line) + 1 + len(tail) > limit:
            kept.append(tail)
            break
        kept.append(line)
        used += len(line) + 1
    return "\n".join(kept)[:limit]
