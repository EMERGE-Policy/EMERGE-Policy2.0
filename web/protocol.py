"""The lines between the hub and a conversation's worker: JSON, one object a line, over a socket pair.

The hub sends `Command`s; the worker answers each with a `Reply` that carries the command's `id`, and on its own
sends `Report`s: what the hub keeps of the conversation, and the calls waiting for the user.

    report      data                                                            sent
    hello       session_id, title, model, since, history (the stored            once, when the conversation is
                conversation's messages), catalog (the node types), status      open
    failed      error                                                           the conversation could not open
    event       an `Event` as `Event.to_dict` has it                            every event from `since` on
    values      run_id, payload: the run's `values` snapshot                    on following a run, then on
                                                                                every change of it
    draft       run_id, status (`GraphFileStatus`), draft (the graph file       the run's graph file changed
                as written, None when it cannot be read)
    status      what `worker.Worker.status` has                                 it changed
    approval    call_id, tool, text: a call waits for the user's approval       the main agent asks
    approved    call_id: it no longer waits                                     answered, or its turn ended

Commands, by `op`, with their `args`:

    submit         text                     a user message to the main agent
    control        action, node_id          interrupt, pause, resume or stop, without the model
    permissions    mode                     ask or full; `full` allows a call waiting for approval
    approve        call_id, decision        once, always or deny
    rename         title                    the conversation's title
    start_robot                             start the recorded simulation where it was
    reset_robot                             start it over from the scene the conversation began in
    node_detail    run_id, node_id          a node's `NodeDetail`
    picture        run_id                   a run this conversation's runtime does not hold (it ended before the
                                            conversation was opened): its status and start, and its graph and node
                                            states from storage, in the shape of a `values` snapshot; None without
                                            a graph
    catalog                                 the node types, as the registry lists them
    close                                   close the conversation; the worker then exits
"""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

# A history or a graph is one line; the default limit of a stream reader (64 KiB) is far too small.
LINE_LIMIT = 256 * 1024 * 1024

Op = Literal[
    "submit",
    "control",
    "permissions",
    "approve",
    "rename",
    "start_robot",
    "reset_robot",
    "node_detail",
    "picture",
    "catalog",
    "close",
]
ReportKind = Literal["hello", "failed", "event", "values", "draft", "status", "approval", "approved"]


class Command(BaseModel):
    """What the hub asks of a worker."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: int
    op: Op
    args: dict[str, Any] = {}


class Reply(BaseModel):
    """A worker's answer to the command `reply`: its result, or why it failed."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    reply: int
    ok: bool
    result: Any = None
    error: str = ""


class Report(BaseModel):
    """What a worker sends unasked."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    report: ReportKind
    data: dict[str, Any] = {}


def line(message: BaseModel) -> bytes:
    """One message, as the line that carries it. Event payloads hold JSON values; anything else is written as
    its text rather than failing the line."""
    return (json.dumps(message.model_dump(), ensure_ascii=False, default=str) + "\n").encode()


def parse_from_worker(data: bytes) -> Reply | Report:
    """A line a worker sent."""
    value = json.loads(data)
    return Report.model_validate(value) if "report" in value else Reply.model_validate(value)
