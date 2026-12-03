"""Tool definitions built from function signatures and docstrings.

`@tool` turns a function into a `Tool`, and the function is all the model is told about it. The
docstring without its `Args:` section is the tool's description, sent whole: what the tool does, when
to use it, what it returns and what to watch out for. Each `Args:` entry is the description of its
parameter in the JSON schema, and the type annotations give the types. A tool without a description,
or a parameter without an annotation and an `Args:` entry, is refused when the tool is made, so no
tool reaches a model half described. No prompt file explains tools: a rule about using a tool belongs
in that tool's docstring.

What a tool works on (a conversation's folder, its runtime...) is not an argument: a tool whose first
parameter is annotated `TurnContext` is handed the turn's context when it is called, and reaches what it
works on through `ctx.deps`, as with Pydantic AI's `RunContext` or the OpenAI Agents SDK's
`RunContextWrapper`. That parameter is left out of the schema. Tools are plain functions defined once, at
import, and an agent takes the ones whose `TurnContext[X]` its deps satisfy: the library's
(emerge/tools_library/) work for every agent; an agent's own tools live with it.

A tool that acts on the real world declares `needs_approval`; whether anyone is asked before such a call is
the agent's choice (the main agent's permission modes, agent/permissions.py). It is True, or a function of
the turn context and the call's validated arguments that returns what the user is asked to approve, or
None when the call needs no approval.

A tool whose results are worth something once they are old declares `old_result`: compaction clears the results
of calls older than an agent's last few replies (agent/context.py), and what `old_result` keeps of one stays
below the note saying the rest was cleared. Without it, only the note stays.

Arguments are validated with Pydantic; bad arguments and exceptions inside the tool become an error
result for the model instead of aborting the loop.
"""

import inspect
import json
import re
import typing
from collections.abc import Awaitable, Callable, Iterable, Iterator
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, create_model

from emerge.agent.state import TurnContext
from emerge.exceptions import ToolError
from emerge.models.types import ImagePart, Message, ToolSpec

_SECTION = re.compile(r"^(args|arguments|parameters|returns?|raises|yields|examples?|notes?)\s*:\s*$", re.IGNORECASE)
# The docstring sections whose entries describe the parameters, one each, instead of the tool.
_PARAMETER_SECTIONS = frozenset({"args", "arguments", "parameters"})
_ARG_ENTRY = re.compile(r"^(\*{0,2}\w+)\s*(?:\(([^)]*)\))?\s*:\s*(.*)$")

# Whether a call needs the user's approval before it runs: never, always, or as a function of the turn context
# and the call's validated arguments, returning what the user is asked to approve or None for no approval.
NeedsApproval = bool | Callable[[TurnContext, dict[str, Any]], Awaitable[str | None] | str | None]
# What of a result stays once compaction clears it: a function of the call's arguments and the result's text.
OldResult = Callable[[dict[str, Any], str], str]


class ToolResult(BaseModel):
    """What a tool hands back to the loop: text, image paths, or both."""

    model_config = ConfigDict(extra="forbid")

    content: str = ""
    images: list[str] = []
    is_error: bool = False

    def to_message(self, tool_call_id: str) -> Message:
        return Message.tool(tool_call_id, self.content or "(no output)", self.images)


class Tool:
    def __init__(
        self,
        fn: Callable[..., Any],
        *,
        name: str | None = None,
        description: str | None = None,
        needs_approval: NeedsApproval = False,
        old_result: OldResult | None = None,
    ) -> None:
        self.fn = fn
        self.name = name or fn.__name__
        self.needs_approval = needs_approval
        self.old_result = old_result
        self.takes_context, args_model = _args_model(fn, self.name)
        self.description = description if description is not None else _description(inspect.getdoc(fn) or "")
        if not self.description:
            raise ToolError(f"tool {self.name!r} needs a description: a docstring, or description=...")
        self.args_model = args_model
        self.spec = ToolSpec(name=self.name, description=self.description, parameters=_without_titles(args_model.model_json_schema()))

    async def approval(self, arguments: dict[str, Any], ctx: TurnContext | None = None) -> str | None:
        """What the user is asked to approve before this call runs, in words for a person; None when the call
        needs no approval. A call whose arguments do not validate needs none: it fails on them anyway."""
        if self.needs_approval is False:
            return None
        try:
            values = self.args_model.model_validate(arguments).model_dump()
        except ValidationError:
            return None
        if self.needs_approval is True:
            return json.dumps(values, ensure_ascii=False, default=str)
        text = self.needs_approval(ctx, values)
        return await text if inspect.isawaitable(text) else text

    async def invoke(self, arguments: dict[str, Any], ctx: TurnContext | None = None) -> ToolResult:
        """Run the tool on the model's arguments; `ctx` is handed to a tool that takes the turn context."""
        if set(arguments) == {"_raw"}:
            return _error(self.name, f"arguments are not valid JSON: {arguments['_raw']}")
        try:
            args = self.args_model.model_validate(arguments)
        except ValidationError as e:
            details = [{"loc": ".".join(str(x) for x in item["loc"]), "msg": item["msg"]} for item in e.errors()]
            return _error(self.name, "invalid arguments", details)
        kwargs = {field: getattr(args, field) for field in type(args).model_fields}
        if self.takes_context and ctx is None:
            return _error(self.name, "this tool works on a turn context, and none was given")
        try:
            value = self.fn(ctx, **kwargs) if self.takes_context else self.fn(**kwargs)
            if inspect.isawaitable(value):
                value = await value
            return _normalize_tool_result(value)
        except Exception as e:  # a failing tool is reported to the model, not raised into the loop
            return _error(self.name, f"{type(e).__name__}: {e}")

    def __repr__(self) -> str:
        return f"Tool({self.name!r})"


class Toolset:
    """Registered tools in registration order; that order is the order sent to the model."""

    def __init__(self, tools: Iterable[Tool] = ()) -> None:
        self._tools: dict[str, Tool] = {}
        self.add(*tools)

    def add(self, *tools: Tool) -> None:
        for tool in tools:
            if tool.name in self._tools:
                raise ToolError(f"duplicate tool name: {tool.name}")
            self._tools[tool.name] = tool

    def remove(self, name: str) -> None:
        del self._tools[name]

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def specs(self) -> list[ToolSpec]:
        return [tool.spec for tool in self._tools.values()]

    def __contains__(self, name: object) -> bool:
        return name in self._tools

    def __iter__(self) -> Iterator[Tool]:
        return iter(self._tools.values())

    def __len__(self) -> int:
        return len(self._tools)


def tool(
    fn: Callable[..., Any] | None = None,
    *,
    name: str | None = None,
    description: str | None = None,
    needs_approval: NeedsApproval = False,
    old_result: OldResult | None = None,
) -> Any:
    """Decorate a sync or async function as a tool: `@tool`, or `@tool(name=..., needs_approval=..., ...)`."""

    def wrap(func: Callable[..., Any]) -> Tool:
        return Tool(func, name=name, description=description, needs_approval=needs_approval, old_result=old_result)

    return wrap if fn is None else wrap(fn)


def _args_model(fn: Callable[..., Any], tool_name: str) -> tuple[bool, type[BaseModel]]:
    """Whether the tool takes the turn context first, and the model of the arguments the model gives."""
    signature = inspect.signature(fn)
    try:
        hints = inspect.get_annotations(fn, eval_str=True)
    except Exception as e:
        raise ToolError(f"tool {tool_name!r} has unresolvable type annotations: {e}") from None
    descriptions = _arg_descriptions(inspect.getdoc(fn) or "")
    parameters = list(signature.parameters.items())
    takes_context = bool(parameters) and _is_turn_context(hints.get(parameters[0][0]))
    fields: dict[str, tuple[Any, Any]] = {}
    for param_name, param in parameters[1:] if takes_context else parameters:
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            raise ToolError(f"tool {tool_name!r} cannot use *args or **kwargs")
        annotation = hints.get(param_name)
        if annotation is None:
            raise ToolError(f"tool {tool_name!r} parameter {param_name!r} needs a type annotation")
        if param_name not in descriptions:
            raise ToolError(f"tool {tool_name!r} parameter {param_name!r} needs a description in the docstring's Args section")
        default = ... if param.default is inspect.Parameter.empty else param.default
        fields[param_name] = (annotation, Field(default=default, description=descriptions[param_name]))
    return takes_context, create_model(
        f"{tool_name}_args",
        __config__=ConfigDict(extra="forbid"),
        **fields,  # type: ignore[call-overload]
    )


def _is_turn_context(annotation: Any) -> bool:
    return annotation is TurnContext or typing.get_origin(annotation) is TurnContext


def _without_titles(schema: Any) -> Any:
    """A JSON schema without the titles Pydantic makes up from names ("Dry Run", "commit_graph_args"): a
    property's name is already its key, so they only add noise to what the model reads. A property that is
    itself called "title" stays: its value is a schema, not a string."""
    if isinstance(schema, dict):
        return {key: _without_titles(value) for key, value in schema.items() if not (key == "title" and isinstance(value, str))}
    if isinstance(schema, list):
        return [_without_titles(item) for item in schema]
    return schema


def _description(doc: str) -> str:
    """The docstring without its parameter section, whose entries describe the parameters instead."""
    kept: list[str] = []
    in_parameters = False
    for line in inspect.cleandoc(doc).splitlines():
        section = _SECTION.match(line.strip())
        if section:
            in_parameters = section.group(1).lower() in _PARAMETER_SECTIONS
        if not in_parameters:
            kept.append(line)
    return "\n".join(kept).strip()


def _arg_descriptions(doc: str) -> dict[str, str]:
    result: dict[str, str] = {}
    in_args = False
    current: str | None = None
    for line in inspect.cleandoc(doc).splitlines():
        stripped = line.strip()
        section = _SECTION.match(stripped)
        if section:
            in_args = section.group(1).lower() in _PARAMETER_SECTIONS
            current = None
            continue
        if not in_args or not stripped:
            continue
        match = _ARG_ENTRY.match(stripped)
        if match:
            current = match.group(1).lstrip("*")
            result[current] = match.group(3).strip()
        elif current is not None:
            result[current] = (result[current] + " " + stripped).strip()
    return result


def _normalize_tool_result(value: Any) -> ToolResult:
    match value:
        case ToolResult():
            return value
        case str():
            return ToolResult(content=value)
        case ImagePart():
            return ToolResult(content=f"Image: {value.path}", images=[value.path])
        case BaseModel():
            return ToolResult(content=value.model_dump_json())
        # Plain JSON values are common for small results (counts, flags, dicts); serialize them as-is.
        case None:
            return ToolResult()
        case bool() | int() | float() | dict() | list() | tuple():
            return ToolResult(content=json.dumps(value, ensure_ascii=False, default=str))
        case _:
            raise TypeError(
                f"tool returned {type(value).__name__}; expected str, ImagePart, ToolResult, a Pydantic model "
                "or a JSON-serializable value"
            )


def error_result(tool_name: str, message: str, details: list[dict[str, str]] | None = None) -> ToolResult:
    """An error the model can read and react to, rather than an exception that breaks the loop."""
    payload: dict[str, Any] = {"tool": tool_name, "error": message}
    if details:
        payload["details"] = details
    return ToolResult(content=json.dumps(payload, ensure_ascii=False), is_error=True)


def _error(tool_name: str, message: str, details: list[dict[str, str]] | None = None) -> ToolResult:
    return error_result(tool_name, message, details)
