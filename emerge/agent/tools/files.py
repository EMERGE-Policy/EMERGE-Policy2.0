"""Reading and editing the conversation's files the way a coding agent does.

The main agent draws and changes the graph by editing `runs/<run_id>/graph.json` with these tools
and then committing it; generated node code and MEMORY.md can be edited the same way. Editing a
file changes nothing by itself: the graph file waits for `commit_graph`, code for
`register_node_code`, and memory is re-indexed the next time it is searched.

Paths are relative to the conversation's folder, `sessions/<session_id>/` (or absolute inside it).
After symlinks are followed a path must still be inside that folder, so the workspace settings
(`config.json` holds the API keys) and other conversations are out of reach. The database under
`.emerge/` is off limits too.
"""

from __future__ import annotations

from pathlib import Path

from emerge.agent.state import RunContext
from emerge.agent.tool import Tool, ToolResult, tool
from emerge.agent.tools import ToolContext
from emerge.exceptions import ToolError

IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})
DEFAULT_LIMIT = 2000
MAX_LINE = 2000


def resolve_path(session_dir: Path, path: str) -> Path:
    """The file `path` names, refused when it leads outside what the main agent may touch."""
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


@tool
def read_file(ctx: RunContext[ToolContext], path: str, offset: int | None = None, limit: int | None = None) -> ToolResult:
    """Read a file of this conversation's folder: a text file comes back with line numbers, an image
    as the image itself, so you see it.

    Use it for the graph file before editing it, node code you generated, MEMORY.md, what nodes
    produced, and any image a message, a node or a memory entry points to. The line numbers are only
    for reading: they are not part of the file, so never copy them into edit_file's old_text. A long
    file comes back 2000 lines at a time; read the rest with offset and limit.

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
    if target.suffix.lower() in IMAGE_SUFFIXES:
        return ToolResult(content=f"Image: {_shown(root, target)}", images=[_shown(root, target)])
    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except UnicodeDecodeError:
        raise ToolError(f"{path} is not a text file") from None
    if not lines:
        return ToolResult(content=f"{_shown(root, target)} is empty")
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
    return ToolResult(content=f"{_shown(root, target)}, lines {start}-{end} of {len(lines)}{more}:\n{body}")


@tool
def edit_file(ctx: RunContext[ToolContext], path: str, old_text: str, new_text: str, replace_all: bool = False) -> str:
    """Replace exact text in a file of this conversation's folder.

    Read the file first, and again after anything may have rewritten it: every successful
    commit_graph rewrites the graph file at the new version. old_text must appear in the file exactly
    once, character for character, whitespace included and without the line numbers read_file shows;
    when it appears several times, take in more of the surrounding text, or set replace_all.

    An edit changes nothing by itself: the graph file takes effect with commit_graph, node code with
    register_node_code. The result says what is still needed.

    Args:
        path: The file, relative to this conversation's folder or absolute inside it; .emerge/ is off
            limits. The file must exist: write_file creates files.
        old_text: The text to replace, copied exactly from the file.
        new_text: The text that replaces it.
        replace_all: Replace every occurrence of old_text instead of requiring exactly one.
    """
    root = ctx.deps.session_dir
    target = resolve_path(root, path)
    if not target.is_file():
        raise ToolError(f"{path} does not exist; write_file creates a file")
    if not old_text:
        raise ToolError("old_text is empty; use write_file to write a whole file")
    if old_text == new_text:
        raise ToolError("old_text and new_text are the same; nothing would change")
    text = target.read_text(encoding="utf-8")
    found = text.count(old_text)
    if found == 0:
        raise ToolError(f"old_text does not appear in {path}; read the file again and copy the text exactly")
    if found > 1 and not replace_all:
        raise ToolError(
            f"old_text appears {found} times in {path}; include more surrounding text to make it unique, "
            "or set replace_all"
        )
    target.write_text(text.replace(old_text, new_text), encoding="utf-8")
    return f"Edited {_shown(root, target)}: replaced {found if replace_all else 1} occurrence(s). {_effect(target, root)}"


@tool
def write_file(ctx: RunContext[ToolContext], path: str, content: str) -> str:
    """Write a whole file of this conversation's folder, creating it and its folders, or replacing
    everything it held.

    Prefer edit_file for a small change to an existing file. Like an edit, writing changes nothing by
    itself: the graph file takes effect with commit_graph, node code with register_node_code.

    Args:
        path: The file, relative to this conversation's folder or absolute inside it; .emerge/ is off
            limits.
        content: The complete new content of the file.
    """
    root = ctx.deps.session_dir
    target = resolve_path(root, path)
    if target.is_dir():
        raise ToolError(f"{path} is a directory")
    existed = target.exists()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    verb = "Replaced" if existed else "Created"
    return f"{verb} {_shown(root, target)} ({len(content.splitlines())} lines). {_effect(target, root)}"


TOOLS: list[Tool] = [read_file, edit_file, write_file]


def _shown(root: Path, path: Path) -> str:
    """`path` as the model writes it: relative to the conversation's folder."""
    return path.relative_to(root.resolve()).as_posix()


def _effect(target: Path, root: Path) -> str:
    """What has to happen next for the edit to take effect."""
    parts = target.relative_to(root.resolve()).parts
    if len(parts) == 3 and parts[0] == "runs" and parts[2] == "graph.json":
        return "The graph file is a draft: nothing changes in the run until commit_graph."
    if parts[:1] == ("code",):
        return "Code takes effect only once registered with register_node_code."
    if target.name == "MEMORY.md":
        return "Memory searches see it right away; the system prompt picks it up after the next compaction."
    return "Writing a file has no effect on the run by itself."
