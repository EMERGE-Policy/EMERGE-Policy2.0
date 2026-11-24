"""Finding, searching and reading the conversation's files: `glob` finds files by their paths, `grep` finds
lines in them, `read_file` reads one.

Paths are relative to the conversation's folder, `sessions/<session_id>/` (or absolute inside it).
After symlinks are followed a path must still be inside that folder, so the workspace settings
(`config.json` holds the API keys) and other conversations are out of reach. The database under
`.emerge/` is off limits too. `resolve_path` and `relative_path` go between the paths a model writes
and the files they name, for every tool that takes or gives one: the main agent's tools that write
files (agent/tools/files.py) follow the same rules through them.

`glob` and `grep` see the same files under a folder: hidden files and folders (names starting with ".",
`.emerge/` among them) are left out, a symlinked folder is not entered, and a file that a symlink leads
out of what `resolve_path` allows is dropped. They come in the natural order of their paths (obs/2 before
obs/10), so the same files always come in the same order.
"""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Annotated

from pydantic import Field

from emerge.agent.state import TurnContext
from emerge.agent.tool import Tool, ToolResult, tool
from emerge.exceptions import ToolError
from emerge.tools_library import LibraryDeps

IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})
DEFAULT_LIMIT = 2000
MAX_LINE = 2000
# How many paths glob shows, and matching lines grep shows, unless asked for another number; and at most.
DEFAULT_MATCHES = 100
MAX_MATCHES = 1000
# How much of a long matching line grep shows, around its first match.
SNIPPET = 200
_DIGITS = re.compile(r"(\d+)")


def resolve_path(session_dir: Path, path: str) -> Path:
    """The file `path` names, refused when it leads outside what an agent may touch."""
    root = session_dir.resolve()
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root):
        raise ToolError(f"{path} is outside this conversation's folder {root}")
    if resolved.relative_to(root).parts[:1] == (".emerge",):
        raise ToolError(".emerge/ holds the runtime's database; it is not for editing")
    return resolved


def relative_path(session_dir: Path, path: str | Path) -> str:
    """`path` as a model writes it: relative to the conversation's folder; as it is when outside it."""
    try:
        return Path(path).resolve().relative_to(session_dir.resolve()).as_posix()
    except ValueError:
        return str(path)


@tool
def read_file(ctx: TurnContext[LibraryDeps], path: str, offset: int | None = None, limit: int | None = None) -> ToolResult:
    """Read a file of this conversation's folder: a text file comes back with line numbers, an image
    as the image itself, so you see it.

    Use it for what nodes produced, any image a message or a node points to, and any other file of the
    conversation. The line numbers are only for reading: they are not part of the file. A long file
    comes back 2000 lines at a time; read the rest with offset and limit.

    Args:
        path: The file, relative to this conversation's folder (e.g. runs/<run_id>/graph.json) or
            absolute inside it. Nothing outside the folder can be read, and .emerge/ (the runtime's
            database) is off limits.
        offset: The first line to show, counting from 1; leave out to start at the top.
        limit: How many lines to show; 2000 when left out.
    """
    root = ctx.deps.session_dir
    target = resolve_path(root, path)
    if not target.is_file():
        raise ToolError(f"{path} does not exist" if not target.exists() else f"{path} is a directory")
    shown = relative_path(root, target)
    if target.suffix.lower() in IMAGE_SUFFIXES:
        return ToolResult(content=f"Image: {shown}", images=[shown])
    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except UnicodeDecodeError:
        raise ToolError(f"{path} is not a text file") from None
    if not lines:
        return ToolResult(content=f"{shown} is empty")
    start = max(1, offset or 1)
    if start > len(lines):
        raise ToolError(f"{path} has {len(lines)} lines; offset {start} is past the end")
    count = limit if limit is not None and limit > 0 else DEFAULT_LIMIT
    chosen = lines[start - 1 : start - 1 + count]
    body = "\n".join(
        f"{number:6d}\t{line if len(line) <= MAX_LINE else line[:MAX_LINE] + ' ...(line cut)'}"
        for number, line in enumerate(chosen, start=start)
    )
    end = start + len(chosen) - 1
    more = f"; {len(lines) - end} more after line {end}" if end < len(lines) else ""
    return ToolResult(content=f"{shown}, lines {start}-{end} of {len(lines)}{more}:\n{body}")


@tool
def glob(
    ctx: TurnContext[LibraryDeps],
    pattern: str,
    path: str = ".",
    limit: Annotated[int, Field(ge=1, le=MAX_MATCHES)] = DEFAULT_MATCHES,
) -> str:
    """Find files of this conversation's folder by their paths, e.g. robot/left/obs/*/observation.json,
    runs/**/*.png or memory/**/*.jpg. Gives their paths relative to this conversation's folder, as read_file
    and every other tool that takes a path takes them.

    `*` matches any part of one file or folder name, `?` one character of it, `[abc]` one of those
    characters, and a `**` segment any number of folders, none included: **/*.json is every JSON file at
    any depth. A pattern is matched, case-sensitive, against the whole path below `path`: *.json finds only
    the JSON files directly in it. Only files are found, not folders. Hidden files and folders (names
    starting with ".", .emerge/ among them) are left out, and so is a file a symlink leads out of this
    conversation's folder.

    The paths come in natural order (obs/2 before obs/10), the same every time; at most `limit` of them,
    with how many match in all.

    Args:
        pattern: The pattern, relative to `path`, with / between folder names.
        path: The folder to search, relative to this conversation's folder or absolute inside it; the whole
            conversation's folder when left out.
        limit: How many paths to show at most, from 1 to 1000.
    """
    root = ctx.deps.session_dir
    folder = resolve_path(root, path)
    if not folder.is_dir():
        problem = "does not exist" if not folder.exists() else "is a file; give the folder to search as path"
        raise ToolError(f"{path} {problem}")
    if pattern.startswith("/"):
        raise ToolError(f"pattern {pattern!r} is absolute; give it relative to path, and the folder to search as path")
    wanted = [part for part in pattern.split("/") if part not in ("", ".")]
    if not wanted:
        raise ToolError("pattern is empty")
    below = folder.relative_to(root.resolve())
    found = [file.as_posix() for file in _files_under(root, folder) if _matches(file.relative_to(below).parts, wanted)]
    where = relative_path(root, folder)
    if not found:
        return f"no file matches {pattern!r} in {where}"
    cut = f"; the first {limit} are shown: narrow the pattern or raise limit" if len(found) > limit else ""
    return f"{len(found)} files match {pattern!r} in {where}{cut}:\n" + "\n".join(found[:limit])


@tool
def grep(
    ctx: TurnContext[LibraryDeps],
    pattern: str,
    path: str = ".",
    include: str | None = None,
    literal: bool = False,
    ignore_case: bool = False,
    limit: Annotated[int, Field(ge=1, le=MAX_MATCHES)] = DEFAULT_MATCHES,
) -> str:
    """Search the text files of this conversation's folder (states and observations, graph files, traces,
    logs, notes, code) for the lines that match a regular expression, in Python's `re` syntax, or with
    literal, that hold a piece of text exactly. Gives each matching line as path:line: text, the path relative
    to this conversation's folder and the line counted from 1, as read_file numbers it.

    Each line is matched on its own, and counts once however often it matches. A line longer than 200
    characters is cut to the part around its first match, "..." marking the cuts. Files that are not text
    (images, binary files) are skipped, and the result says how many; hidden files and folders (.emerge/ among
    them) and files a symlink leads out of this conversation's folder are left out. Files come in natural order
    of their paths (obs/2 before obs/10), lines in order; at most `limit` lines are shown, with how many match
    in all.

    The traces (trace.jsonl) record the conversation itself, its messages and tool calls included, so a search
    of the whole folder also finds text only written in the conversation, the pattern itself among it: give
    `path` to search only the robot's files, a run's nodes, and so on.

    Args:
        pattern: The regular expression to look for; with literal, the exact text.
        path: The file or folder to search, relative to this conversation's folder or absolute inside it;
            the whole conversation's folder when left out.
        include: When `path` is a folder, search only the files whose name matches this glob pattern, e.g.
            *.json; one with a / in it is matched against the whole path below `path` instead, as glob
            matches, e.g. obs/*/state.json.
        literal: Look for `pattern` as plain text rather than as a regular expression.
        ignore_case: Match upper and lower case alike.
        limit: How many matching lines to show at most, from 1 to 1000.
    """
    root = ctx.deps.session_dir
    target = resolve_path(root, path)
    if not target.exists():
        raise ToolError(f"{path} does not exist")
    try:
        expression = re.compile(re.escape(pattern) if literal else pattern, re.IGNORECASE if ignore_case else 0)
    except re.error as e:
        raise ToolError(
            f"pattern {pattern!r} is not a valid regular expression ({e}); set literal to look for it as plain text"
        ) from None
    if target.is_file():
        files = [Path(relative_path(root, target))]
    else:
        below = target.relative_to(root.resolve())
        wanted = include.split("/") if include is not None else []
        files = [
            file for file in _files_under(root, target)
            if include is None or _matches(file.relative_to(below).parts if "/" in include else file.parts[-1:], wanted)
        ]
    lines: list[str] = []
    count = searched = skipped = 0
    matched: set[Path] = set()
    for file in files:
        data = (root / file).read_bytes()
        if file.suffix.lower() in IMAGE_SUFFIXES or b"\0" in data:
            skipped += 1
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            skipped += 1
            continue
        searched += 1
        for number, line in enumerate(text.splitlines(), start=1):
            found = expression.search(line)
            if found is None:
                continue
            count += 1
            matched.add(file)
            if len(lines) < limit:
                if len(line) > SNIPPET:
                    start = max(0, min(found.start() - SNIPPET // 4, len(line) - SNIPPET))
                    cut = line[start : start + SNIPPET]
                    line = ("..." if start else "") + cut + ("..." if start + SNIPPET < len(line) else "")
                lines.append(f"{file.as_posix()}:{number}: {line}")
    what = f"the text {pattern!r}" if literal else f"the regular expression {pattern!r}"
    searched_text = f"{searched} text files searched in {relative_path(root, target)}"
    if skipped:
        searched_text += f", {skipped} files that are not text skipped"
    if not count:
        return f"no line matches {what} ({searched_text})"
    cut = f"; the first {limit} are shown: narrow the search or raise limit" if count > limit else ""
    return f"{count} lines in {len(matched)} files match {what} ({searched_text}){cut}:\n" + "\n".join(lines)


TOOLS: list[Tool] = [read_file, glob, grep]


def _files_under(session_dir: Path, folder: Path) -> list[Path]:
    """The files under `folder`, a folder `resolve_path` gave, as glob and grep see them (see the module's
    docstring): relative to the conversation's folder, in natural order."""
    root = session_dir.resolve()
    found: list[Path] = []
    for directory, folders, names in os.walk(folder):
        folders[:] = [name for name in folders if not name.startswith(".")]
        for name in names:
            file = Path(directory, name)
            if name.startswith(".") or not file.is_file():
                continue
            if file.is_symlink():
                try:
                    resolve_path(root, str(file))
                except ToolError:  # a link out of what an agent may touch
                    continue
            found.append(file.relative_to(root))
    return sorted(
        found, key=lambda file: [int(part) if part.isdigit() else part for part in _DIGITS.split(file.as_posix())]
    )


def _matches(parts: Sequence[str], pattern: Sequence[str]) -> bool:
    """Whether a path, as its folder and file names, matches a glob pattern, as its segments: `**` stands for
    any number of names, and any other segment matches one name as `fnmatch` does."""
    if not pattern:
        return not parts
    if pattern[0] == "**":
        return any(_matches(parts[index:], pattern[1:]) for index in range(len(parts) + 1))
    return bool(parts) and fnmatchcase(parts[0], pattern[0]) and _matches(parts[1:], pattern[1:])
