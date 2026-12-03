"""The task memory's tools: an agent adds to its task memory, edits it and deletes from it as it works.

They act on one agent's own `TaskMemory` (agent/memory.py), so they are made for each agent as it starts, from
its memory: `make_task_memory_tools(task_memory)`. Each answers with the whole memory as it now stands, so the latest
answer always holds the latest state. Images to keep are files of the conversation's folder, named by the same
rules as read_file's paths (tools_library/files.py).
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from emerge.agent.memory import MemoryKind, TaskMemory
from emerge.agent.tool import Tool, ToolResult, tool
from emerge.exceptions import ToolError
from emerge.tools_library.files import IMAGE_SUFFIXES, resolve_path


class ImageToKeep(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(description="An image file in this conversation's folder, as tools and messages name it.")
    description: str = Field(description="One line saying what the image shows.")


def make_task_memory_tools(task_memory: TaskMemory) -> list[Tool]:
    """The tools that add to `task_memory`, edit its entries and delete them."""

    @tool
    def add_memory(kind: MemoryKind, text: str, images: list[ImageToKeep] | None = None) -> ToolResult:
        """Add an entry to your task memory, optionally with images: a lesson you drew, or something you
        know about your task.

        Your task memory is yours alone and lasts as long as your task. As the conversation grows, older
        tool results and images are cleared, down to a note naming each call, and later what came before
        your last replies is summarized; the task memory is kept word for word. Keep in it what you would not
        want to lose: what worked, what did not and why, the goal and how far you are, facts that took effort
        to find, what you saw only in an image, a view that will be hidden later. One point per entry, short
        and able to stand on its own; when something you kept changes, edit its entry instead of adding
        another. Answers with the whole memory, numbered.

        Args:
            kind: experience for a lesson that makes the next attempt better (e.g. grasping the red cup
                from straight above slips; come from the side), task for what you know of the task: the
                goal, how far you are, where things are.
            text: The entry, written so it makes sense on its own later.
            images: Images to keep with the entry; each is copied, so it stays as it is now.
        """
        if not text.strip():
            raise ToolError("the entry is empty")
        to_keep = []
        for image in images or ():
            source = resolve_path(task_memory.session_dir, image.path)
            if not source.is_file():
                raise ToolError(f"{image.path} does not exist")
            if source.suffix.lower() not in IMAGE_SUFFIXES:
                raise ToolError(f"{image.path} is not an image ({', '.join(sorted(IMAGE_SUFFIXES))})")
            to_keep.append((source, image.description.strip()))
        copies = task_memory.add(kind, text.strip(), to_keep)
        return ToolResult(content=task_memory.render(), images=copies)

    @tool
    def edit_memory(number: int, text: str) -> str:
        """Replace the text of an entry of your task memory, keeping its images: when what it says has
        changed (how far you are) or turned out wrong. Answers with the whole memory, numbered.

        Args:
            number: The entry's number, as the memory was last shown.
            text: The entry's new text.
        """
        if not text.strip():
            raise ToolError("the new text is empty; delete_memory deletes an entry")
        task_memory.edit(number, text.strip())
        return task_memory.render()

    @tool
    def delete_memory(number: int) -> str:
        """Delete an entry of your task memory, with its images: when it no longer holds. The entries after
        it move up a number. Answers with the whole memory, numbered.

        Args:
            number: The entry's number, as the memory was last shown.
        """
        task_memory.delete(number)
        return task_memory.render()

    return [add_memory, edit_memory, delete_memory]
