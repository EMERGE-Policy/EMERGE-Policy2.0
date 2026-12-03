"""Connections and start edges, the two kinds of edge between nodes.

A connection lets two nodes send each other messages, both ways, each one addressed to the other
(`NodeContext.send_message`): how an agent node asks a node working for it and hears back, and how a
node hands what it knows to the one that carries on after it. A start edge is a control dependency:
once every source on it has finished as required, the target may start. Start edges carry no data and
live on the target node instance.
"""

from collections.abc import Iterable

from pydantic import BaseModel, ConfigDict

# Written in a graph file where a start edge only needs the source done, with any outcome. No node
# type may declare an outcome by this name.
ANY_OUTCOME = "*"


class Connection(BaseModel):
    """Two nodes that may send each other messages, both ways.

    It is written on `node`, as one of the nodes it is `connected` to in a graph file, and holds for
    `peer` just the same. Which side it is written on matters only to what may change: a node that has
    ended keeps the connections written on it, while one that has not may be connected to any node,
    an ended one too, to hear how it ended.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    node: str
    peer: str

    def joins(self, a: str, b: str) -> bool:
        """Whether this is the connection between `a` and `b`, written on either."""
        return {self.node, self.peer} == {a, b}


class StartSource(BaseModel):
    """One source on a start edge and what it must have finished with.

    `outcome=None` means "done", matching any outcome the source actually declared when it ended.
    A source that ended without an outcome (stopped, crashed) satisfies nothing.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    # A reference: whether the node exists and declares the outcome is for validation to report,
    # with an issue code, not for the model to raise.
    node: str
    outcome: str | None = None

    def __str__(self) -> str:
        # "v[success]" asks for that outcome; a bare "v" for any.
        return self.node if self.outcome is None else f"{self.node}[{self.outcome}]"


class StartEdge(BaseModel):
    """An all-of group: the target starts once every source here has finished as required.

    A node with several start edges starts when any one of them fires, and only once. An edge with
    no sources can never fire; it is accepted here so that validation can report it by node instead
    of the model raising before the graph exists.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    sources: tuple[StartSource, ...] = ()

    def __str__(self) -> str:
        return " and ".join(str(source) for source in self.sources) or "(no sources)"


def start_edges_from_after(after: Iterable[str]) -> tuple[StartEdge, ...]:
    """What `after=[...]` stands for: one start edge on which each listed node only has to be done.

    Nothing listed means no start edge at all, i.e. a root, never an edge without sources.
    """
    nodes = tuple(dict.fromkeys(after))
    return (StartEdge(sources=tuple(StartSource(node=node) for node in nodes)),) if nodes else ()
