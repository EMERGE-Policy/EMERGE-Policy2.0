"""Memory: the global memory every agent of a workspace is given, and the task memory each agent keeps.

    global memory   <workspace>/memory/MEMORY.md, written by the user: experience for every agent, in text
                    and images (`![what it shows](image.png)`, the path relative to that folder). The main
                    agent and node agents alike are given the same one, and none of them changes it.
    task memory     what one agent keeps while it works on its task: the lessons it draws (`experience`) and
                    what it knows of the task (`task`). It starts empty, only its agent sees and changes it,
                    and it ends with the task: the main agent's with the conversation, a node agent's with
                    its instance.

Neither may change the start of a request a provider has cached:

- The global memory is read when the agent starts, and again only when compaction rebuilds the preamble
  (agent/context.py), into one message right after the system text: the two are the agent's preamble. It is
  not part of the history, so compaction never folds it into a summary. Its images are copied into the
  conversation's `global_memory/`, named by their content: a request reads its image files every time it is
  sent, so an image the user edits must not change what a running agent sends.
- The task memory never goes in front of the conversation. Every change comes back as a tool result at the
  end, with the whole memory as it now stands, so the latest result always holds the latest state. When
  compaction replaces the older turns with a summary, the whole task memory follows the summary word for
  word, images included: compaction rewrites everything after the preamble anyway.
- `RecentImages` (agent/middleware.py) leaves the preamble alone, the global memory's images with it. The
  images a task memory keeps count as any other: an older one goes as a line naming its file, and the memory
  still names each image with what it shows.

A task memory lives in its agent's folder, under `task_memory/` (the conversation's folder for the main agent,
its instance's for a node agent): memory.json, and the images it keeps, copied in by content and never
deleted, since an earlier tool result may still show one. The tools that change it are made for each agent
from its `TaskMemory` (tools_library/memory.py).
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from emerge.exceptions import ToolError
from emerge.models.types import ImagePart, Message, Part, TextPart

logger = logging.getLogger(__name__)

MemoryKind = Literal["experience", "task"]

# In the conversation's folder: the global memory's images, as its agents were given them.
_GLOBAL_MEMORY_DIR = "global_memory"
_GLOBAL_MEMORY_HEADER = (
    "[Global memory] Experience the user wrote down for every agent of this workspace. It stays the same "
    "while you work: follow it where it applies."
)
# An image in the global memory's markdown: ![what it shows](path).
_MARKDOWN_IMAGE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)\)")
# In an agent's folder: its task memory, the file and the images it keeps.
_TASK_MEMORY_DIR = "task_memory"
_TASK_MEMORY_FILE = "memory.json"


def load_global_memory(path: Path, session_dir: Path) -> Message | None:
    """The global memory in `path` as the message an agent is given after its system text, its images copied
    into the conversation's global_memory/; None when the file is missing or empty.

    An image the file names but that is not there stays in the message as the text it was written as, with a
    warning.
    """
    text = path.read_text(encoding="utf-8").strip() if path.is_file() else ""
    if not text:
        return None
    parts: list[Part] = [TextPart(text=_GLOBAL_MEMORY_HEADER)]
    start = 0
    for match in _MARKDOWN_IMAGE.finditer(text):
        image = path.parent / match.group(2)
        if not image.is_file():
            logger.warning("global memory %s names %s, which is not there", path, image)
            continue
        parts += [
            TextPart(text=text[start : match.start()] + match.group(1)),
            ImagePart(path=_keep_image(image, session_dir / _GLOBAL_MEMORY_DIR, session_dir)),
        ]
        start = match.end()
    parts.append(TextPart(text=text[start:]))
    # Anthropic refuses a text block that is empty or only whitespace.
    return Message(role="user", content=[part for part in parts if not isinstance(part, TextPart) or part.text.strip()])


class _KeptImage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    # The copy in the task memory's folder, relative to the conversation's folder, as requests name images.
    path: str
    # One line saying what it shows.
    description: str


class _Entry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    text: str
    images: tuple[_KeptImage, ...] = ()


class _Entries(BaseModel):
    """memory.json: the entries of each kind, in the order they are numbered."""

    model_config = ConfigDict(extra="forbid")

    experience: list[_Entry] = []
    task: list[_Entry] = []


class TaskMemory:
    """The task memory of the agent whose folder is `agent_dir`: memory.json in its task_memory/, and the images
    it keeps beside it.

    The file is all there is: every call reads it, every change writes it back whole. Entries are numbered from
    1 in the order `render` shows them, the experience first, then the task, so deleting one moves the later
    ones up.
    """

    def __init__(self, session_dir: Path, agent_dir: Path) -> None:
        # The conversation's folder: the paths of the images are relative to it, as requests name images.
        self.session_dir = session_dir
        self.folder = agent_dir / _TASK_MEMORY_DIR

    def add(self, kind: MemoryKind, text: str, images: Sequence[tuple[Path, str]]) -> list[str]:
        """Add an entry of `kind` with `images`, each a file and what it shows, copied in; returns the copies'
        paths."""
        kept = tuple(
            _KeptImage(path=_keep_image(source, self.folder, self.session_dir), description=description)
            for source, description in images
        )
        entries = self._load()
        (entries.experience if kind == "experience" else entries.task).append(_Entry(text=text, images=kept))
        self._save(entries)
        return [image.path for image in kept]

    def edit(self, number: int, text: str) -> None:
        """Give entry `number` new text, keeping its images. Raises ToolError for a number no entry has."""
        entries = self._load()
        section, index = _locate(entries, number)
        section[index] = section[index].model_copy(update={"text": text})
        self._save(entries)

    def delete(self, number: int) -> None:
        """Delete entry `number`; the files of its images stay. Raises ToolError for a number no entry has."""
        entries = self._load()
        section, index = _locate(entries, number)
        del section[index]
        self._save(entries)

    def render(self) -> str:
        """The whole memory as its agent is shown it: numbered entries under Experience and Task, each image a
        line with its path and what it shows."""
        entries = self._load()
        lines = ["[Task memory]"]
        number = 0
        for title, section in (("Experience", entries.experience), ("Task", entries.task)):
            lines.append(f"{title}:" if section else f"{title}: none")
            for entry in section:
                number += 1
                first, *rest = entry.text.splitlines()
                lines.append(f"{number}. {first}")
                lines += [f"   {line}" if line else "" for line in rest]
                lines += [f"   image {image.path}: {image.description}" for image in entry.images]
        return "\n".join(lines)

    def images(self) -> list[str]:
        """The paths of the images the memory keeps, in the order `render` names them."""
        entries = self._load()
        return [image.path for entry in (*entries.experience, *entries.task) for image in entry.images]

    def _load(self) -> _Entries:
        path = self.folder / _TASK_MEMORY_FILE
        return _Entries.model_validate_json(path.read_bytes()) if path.is_file() else _Entries()

    def _save(self, entries: _Entries) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        (self.folder / _TASK_MEMORY_FILE).write_text(entries.model_dump_json(indent=2), encoding="utf-8")


def _locate(entries: _Entries, number: int) -> tuple[list[_Entry], int]:
    """The section holding entry `number`, and the entry's index in it."""
    experience = len(entries.experience)
    count = experience + len(entries.task)
    if 1 <= number <= experience:
        return entries.experience, number - 1
    if experience < number <= count:
        return entries.task, number - 1 - experience
    raise ToolError(f"no entry {number}; " + (f"the last entry is {count}" if count else "the task memory is empty"))


def _keep_image(source: Path, folder: Path, session_dir: Path) -> str:
    """Copy `source` into `folder`, named by its content, and return the copy's path relative to `session_dir`.

    Copying the same image again leaves the one file. The copy is written under a name of its own first and
    then renamed: agents starting together copy the same global memory images at once, and none may read a
    half-written one.
    """
    data = source.read_bytes()
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{hashlib.sha256(data).hexdigest()}{source.suffix.lower()}"
    if not target.exists():
        temporary = target.with_name(f".{target.name}.{os.getpid()}")
        temporary.write_bytes(data)
        temporary.replace(target)
    return target.relative_to(session_dir).as_posix()
