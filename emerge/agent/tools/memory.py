"""Writing and searching memory: the conversation's own MEMORY.md, in its folder.

No other conversation's memory can be read or written here.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from emerge.agent.memory import MemoryImage
from emerge.agent.state import TurnContext
from emerge.agent.tool import Tool, tool
from emerge.agent.tools import MainAgentDeps
from emerge.exceptions import ToolError
from emerge.tools_library.files import IMAGE_SUFFIXES, relative_path, resolve_path


class ImageToKeep(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(
        description="An image file in this conversation's folder, or a node's reference directory "
        "(runs/<run>/nodes/<node>/<instance>/<port>/<key>/) holding exactly one image."
    )
    description: str = Field(description="One line saying what the image shows.")


@tool
async def write_memory(ctx: TurnContext[MainAgentDeps], text: str, images: list[ImageToKeep] | None = None) -> str:
    """Keep something in this conversation's memory, as one entry of its MEMORY.md, optionally with
    images.

    Keep what will matter later and is not already in the conversation's files: a preference or
    correction from the user, a fact about the environment or a node type that took effort to find
    out, a lesson from a failure. Images are copied into memory, so they stay as they were when the
    original changes. To correct or remove an entry, edit memory/MEMORY.md with edit_file: searches
    see the change at once, the memory in your instructions after the next compaction.

    Args:
        text: The entry: one fact, preference or lesson, written so it makes sense on its own later.
        images: Images to keep with the entry.
    """
    if not text.strip():
        raise ToolError("the entry is empty")
    deps = ctx.deps
    kept = [MemoryImage(_resolve_image_path(deps.session_dir, image.path), image.description.strip(), image.path) for image in images or ()]
    block = await deps.memory.write(text, kept)
    return f"Written to {relative_path(deps.session_dir, deps.memory.path)}:\n{block}"


@tool
async def search_memory(ctx: TurnContext[MainAgentDeps], query: str, limit: int = 10) -> str:
    """Search this conversation's memory by keywords (words or Chinese text), when earlier knowledge
    may help and the memory in your instructions does not show it.

    Returns the matching entries, best first, with the paths of the images they keep; open an image
    with read_file to see it.

    Args:
        query: Keywords; every one must appear in an entry.
        limit: The most entries to return.
    """
    results = await ctx.deps.memory.search(query, limit=max(1, limit))
    if not results:
        return f"No memory entry matches {query!r}."
    lines = []
    for result in results:
        lines.append(result.text)
        lines += [f"    image {asset.path}: {asset.description}" for asset in result.images]
    return "\n".join(lines)


TOOLS: list[Tool] = [write_memory, search_memory]


def _resolve_image_path(session_dir: Path, path: str) -> Path:
    target = resolve_path(session_dir, path)
    if target.is_dir():
        images = sorted(p for p in target.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES)
        if len(images) != 1:
            raise ToolError(f"{path} holds {len(images)} images; name the image file itself")
        target = images[0]
    if not target.is_file():
        raise ToolError(f"{path} does not exist")
    if target.suffix.lower() not in IMAGE_SUFFIXES:
        raise ToolError(f"{path} is not an image ({', '.join(sorted(IMAGE_SUFFIXES))})")
    return target
