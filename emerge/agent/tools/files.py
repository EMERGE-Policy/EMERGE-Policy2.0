"""Editing the conversation's files the way a coding agent does.

The main agent draws and changes the graph by editing `runs/<run_id>/graph.json` with these tools
and then committing it; generated node code and MEMORY.md can be edited the same way. Editing a
file changes nothing by itself: the graph file waits for `commit_graph`, code for
`register_node_code`, and memory is re-indexed the next time it is searched. Reading is the
library's `read_file`, and paths follow its rules (emerge/tools_library/files.py).
"""

from __future__ import annotations

from pathlib import Path

from emerge.agent.state import TurnContext
from emerge.agent.tool import Tool, tool
from emerge.agent.tools import MainAgentDeps
from emerge.exceptions import ToolError
from emerge.tools_library.files import relative_path, resolve_path


@tool
def edit_file(ctx: TurnContext[MainAgentDeps], path: str, old_text: str, new_text: str, replace_all: bool = False) -> str:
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
    return f"Edited {relative_path(root, target)}: replaced {found if replace_all else 1} occurrence(s). {_how_edit_takes_effect(target, root)}"


@tool
def write_file(ctx: TurnContext[MainAgentDeps], path: str, content: str) -> str:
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
    return f"{verb} {relative_path(root, target)} ({len(content.splitlines())} lines). {_how_edit_takes_effect(target, root)}"


TOOLS: list[Tool] = [edit_file, write_file]


def _how_edit_takes_effect(target: Path, root: Path) -> str:
    """What has to happen next for the edit to take effect."""
    parts = target.relative_to(root.resolve()).parts
    if len(parts) == 3 and parts[0] == "runs" and parts[2] == "graph.json":
        return "The graph file is a draft: nothing changes in the run until commit_graph."
    if parts[:1] == ("code",):
        return "Code takes effect only once registered with register_node_code."
    if target.name == "MEMORY.md":
        return "Memory searches see it right away; the system prompt picks it up after the next compaction."
    return "Writing a file has no effect on the run by itself."
