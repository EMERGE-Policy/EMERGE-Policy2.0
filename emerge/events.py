import time
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any, Self


class EventType(StrEnum):
    RUN_STARTED = "run.started"
    RUN_FINISHED = "run.finished"

    NODE_STATE = "node.state"
    NODE_REPORT = "node.report"
    NODE_CUSTOM = "node.custom"
    NODE_ASK = "node.ask"
    NODE_ANSWER = "node.answer"
    # A message reached a node (NodeMessage), or waits for it to start: from the main agent or from a
    # node connected to it, its `sender` in it.
    NODE_MESSAGE = "node.message"
    # A node sent a message to a node connected to it: the NodeMessage, and the node it went `to`.
    NODE_MESSAGE_SENT = "node.message_sent"
    # A log record of a node's process: what its code logged or printed, and its warnings ({level, logger, message}).
    NODE_LOG = "node.log"

    MODEL_STARTED = "model.started"
    # A piece of a reply as it streams in, for showing it live; the reply comes whole in its agent.message.
    MODEL_TOKEN = "model.token"
    MODEL_FINISHED = "model.finished"
    MODEL_USAGE = "model.usage"

    TOOL_STARTED = "tool.started"
    TOOL_FINISHED = "tool.finished"

    GRAPH_PATCHED = "graph.patched"

    # A message entered an agent's conversation, whole: an input of its turn (`role` user, `text`), or
    # a reply of its model (`role` assistant, `text` and `reasoning`).
    AGENT_MESSAGE = "agent.message"
    # An agent's history was compacted before a request (agent/context.py): `how` it was (cleared or summarized),
    # about how many tokens the request held `before`, and about how many of them compaction `freed`. Both are
    # estimates; what the request then holds, the next model.usage says.
    AGENT_COMPACTED = "agent.compacted"


@dataclass(slots=True)
class Event:
    type: str
    timestamp: float = field(default_factory=time.time)
    run_id: str | None = None
    node_id: str | None = None
    # The node instance that produced the event. A replaced node keeps its id, so this is what lets
    # the runtime drop a late event from the instance that was replaced.
    instance_id: str | None = None
    # Position on the run's graph-wide timeline (see graph.messages.NodeMessage), stamped by the bus on what
    # nodes and the main agent say to each other; None on process events such as model tokens.
    content_time: int | None = None
    acts_on_environment: bool | None = None
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["type"] = str(self.type)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        return cls(**data)
