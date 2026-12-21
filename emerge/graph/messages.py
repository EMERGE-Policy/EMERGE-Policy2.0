"""Messages and references: the data that crosses a node boundary.

A `NodeMessage` is sent to one node, by the main agent or by a node connected to it. It carries text,
a small JSON structure and references; content bodies (images, point clouds) live in the conversation's
folder and are reached through a `Ref`, never carried in a message. A `Peer` is what a node knows of a
node connected to it.
"""

from collections.abc import Mapping
from typing import Annotated, Any, Literal, NoReturn

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, PlainSerializer, field_validator

# Node ids, outcomes and ref folders name directories and are written in graph files: no dots, so none
# is "." or "..", and no whitespace.
NAME_PATTERN = r"^[^.\s]+$"
# A ref key names a directory under runs/<run_id>/nodes/..., so these would leave it.
_KEY_SEPARATORS = "/\\"
_KEY_RESERVED = frozenset({".", ".."})


def _read_only(self: object, *args: object, **kwargs: object) -> NoReturn:
    raise TypeError(f"{type(self).__name__} is read-only")


# dict / list subclasses rather than proxies: they still compare equal to plain JSON data, encode
# with json.dumps, and pickle into a spawned node process.
class FrozenDict(dict[str, Any]):
    __setitem__ = __delitem__ = __ior__ = _read_only
    clear = pop = popitem = setdefault = update = _read_only

    def __reduce__(self) -> tuple[Any, ...]:
        return (type(self), (dict(self),))


class FrozenList(list[Any]):
    __setitem__ = __delitem__ = __iadd__ = __imul__ = _read_only
    append = extend = insert = pop = remove = clear = sort = reverse = _read_only

    def __reduce__(self) -> tuple[Any, ...]:
        return (type(self), (list(self),))


def freeze(value: Any) -> Any:
    """Deep read-only copy of JSON-like data."""
    if isinstance(value, Mapping):
        return FrozenDict({key: freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return FrozenList(freeze(item) for item in value)
    return value


def thaw(value: Any) -> Any:
    """Plain mutable copy of frozen data, for callers that edit it or hand it on as JSON."""
    if isinstance(value, Mapping):
        return {key: thaw(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [thaw(item) for item in value]
    return value


# JSON-like field of an immutable model. Graph versions share node specs, so a mutable dict here
# would let an edit made through one version show up in every other.
FrozenJson = Annotated[Mapping[str, Any], AfterValidator(freeze), PlainSerializer(thaw)]


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Ref(_Frozen):
    """A reference to one piece of content a node wrote.

    The scope is (producer, producer_instance, folder, key), composed by the framework: a node never
    builds a path itself, it asks `NodeContext.ref_dir()` for the directory. `folder` and `key` are the
    producer's choice: a folder for one kind of content ("previews"), a key for one piece of it. The
    same key in two folders, or written by an instance and again by the instance that replaced it,
    makes two different references. The reference carries no time of its own; the message that
    carried it has `content_time`.
    """

    producer: str = Field(pattern=NAME_PATTERN)
    producer_instance: str = Field(min_length=1)
    folder: str = Field(pattern=NAME_PATTERN)
    key: str = Field(min_length=1)

    @field_validator("key")
    @classmethod
    def _key_is_a_directory_name(cls, value: str) -> str:
        # The key becomes a directory name, so it must not climb out of the reference directory.
        if value in _KEY_RESERVED or any(char in value for char in _KEY_SEPARATORS):
            raise ValueError(f"ref key {value!r} must not be '.' or '..' or contain '/', '\\'")
        return value


class NodeMessage(_Frozen):
    """A message sent to one node: by the main agent, or by a node connected to it.

    The framework only delivers it, in the order sent; whether the node reads it and what it means
    are up to the node. One sent to a node that has not started waits for it and reaches it first
    thing once it runs. Execution fills `sender`, `seq` (numbered per instance that gets it),
    `timestamp` and `content_time`; the sender supplies `text`, `data`, `refs` and, when the payload is
    about an observation, its `tick`. A node whose type takes requests (`Node.Request`) gets every message
    with one as its `data`.

    Content time is the message's place on the run's one graph-wide timeline: a single increasing
    integer the bus stamps as it delivers, so a larger number is always later, across nodes too. The
    same counter stamps the node state records and the events nodes and the main agent send each
    other (`Event.content_time`, None on process events such as model tokens). `timestamp` is the
    wall-clock moment it was sent and answers a different question.

    `tick` is the robot observation the payload is about, as the snapshot that produced it gives it, or
    None when the message is not about one. It is supplied by the sender, not stamped by the bus: content
    can be about an older snapshot and still arrive later on `content_time`'s timeline.

    `data` holds small JSON structures (a request, counts, flags). Content bodies belong in the
    conversation's folder and are reached through `refs`.
    """

    # MAIN_AGENT_ID, or the id of the node that sent it.
    sender: str
    seq: int = Field(ge=1)
    timestamp: float
    content_time: int = Field(ge=0)
    tick: int | None = Field(default=None, ge=0)
    text: str = ""
    data: FrozenJson | None = None
    refs: tuple[Ref, ...] = ()


class Peer(_Frozen):
    """A node connected to another, as that other one sees it."""

    node: str
    type: str
    # The main agent's line on what this instance does.
    description: str = ""
    # The JSON schema of the requests it takes (its type's `Node.Request`), whose description says what
    # it does with one and what it sends back; None when it takes none.
    request: FrozenJson | None = None
    # pending: it has not started, and what is sent to it waits for it; running: it takes messages
    # now; ended: it takes none any more.
    state: Literal["pending", "running", "ended"] = "pending"
    # How an ended one ended: the outcome it returned, None when it ended without one (it failed, was
    # stopped or never started), and why, in its own words or as the error it failed with.
    outcome: str | None = None
    reason: str | None = None
