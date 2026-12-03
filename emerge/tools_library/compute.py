"""Computing with the numbers, vectors and matrices an agent gives: `compute`.

An agent works out displacements, distances, changes of frame and statistics here rather than in its head, with
NumPy and the robot layer's own frame functions (robot/base/protocol/frames.py), so a pose it carries to another
frame lands where the simulation would put it. A call is a short program in a small part of Python: assignments,
then one expression whose value is the result. It works on what the call gives and nothing else: each call starts
afresh from its inputs and the names below, and reads no file, no robot and nothing of an earlier call.

What a program may use is listed, and checked on its syntax tree before it runs:

    statements    assignments (x = ..., a, b = ..., x += ...) and expressions
    expressions   arithmetic (@ multiplies matrices), comparisons, conditional expressions, indexing and
                  slicing, lists, tuples, dicts, comprehensions, calls
    names         the inputs; `np` and `math`, holding only the functions in `_NUMPY`, `_LINALG`, `_MATH`;
                  the built-ins in `_BUILTINS`; the frame functions
    attributes    those of `np` and `math`, and the array and dict ones in `_ATTRIBUTES`

Nothing else: no imports, no definitions, no loops but comprehensions, no name or attribute starting with "_",
no other built-in. So a program reaches no file, no network and nothing of the process it runs in.
"""

from __future__ import annotations

import ast
import builtins
import json
import keyword
import math
from types import SimpleNamespace
from typing import Any

import numpy as np

from robot.base.protocol.frames import matrix_pose, pose_matrix, pose_to_body, pose_to_world

from emerge.agent.tool import Tool, tool
from emerge.exceptions import ToolError
from emerge.tools_library import DECIMALS

# The longest result a call gives, in characters of JSON: a result goes whole into the agent's context.
MAX_RESULT = 20_000
# What a program finds in `np`, `np.linalg` and `math`.
_NUMPY = (
    "array", "zeros", "ones", "eye", "arange", "linspace", "stack", "vstack", "hstack", "concatenate", "append",
    "reshape", "transpose", "diag", "outer", "cross", "dot", "inner", "matmul", "trace",
    "sum", "prod", "cumsum", "diff", "mean", "average", "median", "std", "var", "cov", "percentile",
    "min", "max", "argmin", "argmax", "sort", "argsort", "minimum", "maximum", "clip", "where",
    "abs", "sign", "sqrt", "square", "exp", "log", "log10", "sin", "cos", "tan", "arcsin", "arccos", "arctan",
    "arctan2", "hypot", "degrees", "radians", "deg2rad", "rad2deg", "round", "floor", "ceil",
    "allclose", "isclose", "isnan", "isfinite", "pi", "e", "inf", "nan",
)
_LINALG = ("norm", "inv", "pinv", "solve", "lstsq", "det", "matrix_rank", "svd", "eigh")
_MATH = (
    "pi", "e", "tau", "inf", "sqrt", "exp", "log", "log10", "sin", "cos", "tan", "asin", "acos", "atan", "atan2",
    "hypot", "dist", "degrees", "radians", "floor", "ceil", "isclose",
)
_BUILTINS = (
    "abs", "all", "any", "bool", "dict", "enumerate", "float", "int", "len", "list", "max", "min", "range",
    "reversed", "round", "sorted", "sum", "tuple", "zip",
)
# Every name a program starts with, besides its inputs.
_NAMES: dict[str, Any] = {
    "np": SimpleNamespace(
        **{name: getattr(np, name) for name in _NUMPY},
        linalg=SimpleNamespace(**{name: getattr(np.linalg, name) for name in _LINALG}),
    ),
    "math": SimpleNamespace(**{name: getattr(math, name) for name in _MATH}),
    **{name: getattr(builtins, name) for name in _BUILTINS},
    "pose_to_body": pose_to_body,
    "pose_to_world": pose_to_world,
    "pose_matrix": pose_matrix,
    "matrix_pose": matrix_pose,
}
# The attributes a program may read: of `np` and `math`, and of arrays and dicts.
_ATTRIBUTES = frozenset({
    *_NUMPY, "linalg", *_LINALG, *_MATH,
    "T", "shape", "ndim", "size", "reshape", "flatten", "ravel", "transpose", "tolist", "item", "copy",
    "sum", "mean", "std", "var", "min", "max", "argmin", "argmax", "round", "dot", "clip", "cumsum", "any", "all",
    "keys", "values", "items", "get",
})
# The kinds of syntax a program may use.
_SYNTAX = (
    ast.Module, ast.Assign, ast.AugAssign, ast.Expr, ast.Name, ast.Constant, ast.Attribute, ast.Subscript,
    ast.Slice, ast.Starred, ast.List, ast.Tuple, ast.Dict, ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare,
    ast.IfExp, ast.Call, ast.keyword, ast.ListComp, ast.DictComp, ast.GeneratorExp, ast.comprehension,
    ast.operator, ast.unaryop, ast.boolop, ast.cmpop, ast.expr_context,
)


@tool
def compute(expression: str, inputs: dict[str, Any] | None = None) -> dict[str, Any]:
    """Compute with numbers, vectors and matrices you give: the displacement and distance between two poses,
    norms, angles in degrees or radians, matrix products, transposes, inverses, linear systems, statistics of
    measurements (mean, standard deviation, error), and points or poses carried from one frame to another by a
    transform you have, such as a camera's extrinsics or a body's base pose. Use it rather than working numbers
    out yourself.

    `expression` is a short program in a small part of Python: assignments, one per line, then one expression
    whose value is the result. It sees only `inputs` and the names below, nothing of an earlier call, and reads
    no file or robot: pass it the numbers it needs, e.g. the poses read_state gave.
    - np: NumPy's array functions (np.array, np.mean, np.std, np.cross, np.degrees, np.linalg.norm,
      np.linalg.inv, np.linalg.solve, np.linalg.det, ...); math: Python's math functions. `@` multiplies
      matrices, `.T` transposes.
    - pose_to_world(base_pose, pose) and pose_to_body(base_pose, pose): a pose [x, y, z, qw, qx, qy, qz] from a
      body's own frame to the world's and back, base_pose being where the body's base stands. pose_matrix(pose):
      the pose's 4x4 matrix, which takes [x, y, z, 1] from the frame the pose places to the frame it is given in.
      matrix_pose(matrix), its inverse: the pose of a 4x4 matrix whose rotation's columns are where the frame's
      x, y and z axes point (right-handed, z = x × y) and whose last column is the position; the way to a pose
      that points an end effector's axes where you want them.
    - The built-ins abs, min, max, sum, len, range, round, sorted, zip, enumerate, list, dict, float, int, ...,
      and comprehensions. No imports, definitions, other loops, or names starting with "_".

    An input that is a list of numbers, or of lists of numbers all the same length, arrives as a NumPy array; a
    dict keeps its keys and has its values converted alike, so a whole tool result can be one input. The result
    is JSON: {"result": ...}, an array as nested lists along with its "shape"; end with a dict to get several
    named values; a result longer than 20000 characters of JSON is refused, so return what you need of a large
    array. Its numbers keep 3 decimal places. Numbers carry no units: the robot's are metres and radians, an
    image's are pixels. A mistake (an unknown name, shapes that do not fit, a singular matrix) comes back as an
    error to fix.

    Example: expression "d = b[:3] - a[:3]\\n{'displacement': d, 'distance': np.linalg.norm(d)}" with inputs
    {"a": [0.10, 0.0, 0.15, 1, 0, 0, 0], "b": [0.12, 0.03, 0.15, 1, 0, 0, 0]}.

    Args:
        expression: The program: assignments, one per line, then the expression whose value is the result.
        inputs: The values the program works on, by name: numbers, lists, dicts, strings. Each name must be a
            Python name not starting with "_" and not one of the names above.
    """
    try:
        tree = ast.parse(expression, mode="exec")
    except SyntaxError as e:
        raise ToolError(f"line {e.lineno}: {e.msg}") from None
    if not tree.body or not isinstance(tree.body[-1], ast.Expr):
        raise ToolError("the program must end with an expression: its value is the result")
    for node in ast.walk(tree):
        line = f"line {getattr(node, 'lineno', 1)}"
        if not isinstance(node, _SYNTAX):
            raise ToolError(f"{line}: {type(node).__name__} is not allowed; a program is assignments and expressions")
        if isinstance(node, ast.Name) and node.id.startswith("_"):
            raise ToolError(f"{line}: names starting with '_' are not allowed")
        if isinstance(node, ast.Attribute) and node.attr not in _ATTRIBUTES:
            raise ToolError(f"{line}: attribute {node.attr!r} is not available; see the names this tool describes")
    scope: dict[str, Any] = {"__builtins__": {}, **_NAMES}
    for name, value in (inputs or {}).items():
        if not name.isidentifier() or keyword.iskeyword(name) or name.startswith("_"):
            raise ToolError(f"input {name!r} is not a name a program can use; give a Python name not starting with '_'")
        if name in _NAMES:
            raise ToolError(f"input {name!r} would hide the {name!r} a program has; give it another name")
        scope[name] = _from_json(value)
    *body, last = tree.body
    exec(compile(ast.Module(body=body, type_ignores=[]), "<compute>", "exec"), scope)
    value = eval(compile(ast.Expression(body=last.value), "<compute>", "eval"), scope)
    result = {"result": _to_json(value)}
    if isinstance(value, np.ndarray):
        result["shape"] = list(value.shape)
    size = len(json.dumps(result))
    if size > MAX_RESULT:
        raise ToolError(
            f"the result is {size} characters of JSON, more than the {MAX_RESULT} a call may give; "
            "return what you need of it: a slice, a few named values, a summary such as a mean or norm"
        )
    return result


TOOLS: list[Tool] = [compute]


def _from_json(value: Any) -> Any:
    """An input as a program sees it: a list of numbers, or of such lists all the same length, as a NumPy array of
    floats; a dict with its values converted alike; anything else as it is."""
    if isinstance(value, dict):
        return {key: _from_json(item) for key, item in value.items()}
    if isinstance(value, list):
        try:
            return np.array(value, dtype=float)
        except (TypeError, ValueError):
            return [_from_json(item) for item in value]
    return value


def _to_json(value: Any) -> Any:
    """A program's result as JSON: arrays as nested lists, NumPy numbers as Python ones, floats to DECIMALS
    places. Raises ToolError for what has no such form (a complex number, a function...)."""
    match value:
        case np.ndarray():
            return _to_json(value.tolist())
        case np.generic():
            return _to_json(value.item())
        case float():
            return round(value, DECIMALS)
        case bool() | int() | str() | None:
            return value
        case dict():
            return {str(key): _to_json(item) for key, item in value.items()}
        case list() | tuple():
            return [_to_json(item) for item in value]
    raise ToolError(
        f"the result holds a {type(value).__name__}, which has no JSON form; "
        "return numbers, arrays, lists or dicts of them"
    )
