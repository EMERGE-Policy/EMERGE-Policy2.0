"""Skills: written procedures an agent loads when one applies to what it is about to do.

An agent's skills ship with its code, in a `skills/` folder next to it: the agent of every `robot_agent`
node has emerge/nodes/robot_agent/skills/. A skill is a markdown file with YAML frontmatter: `name` and
`description` say when it applies, the body is the procedure. They are disclosed step by step, as with
Anthropic's Agent Skills: the agent sees each skill's name and description in the description of its
`use_skill` tool, and loads a body only when it needs it. Files are read once, when the agent starts, and
never reloaded.
"""

import logging
import re
from dataclasses import dataclass
from pathlib import Path

from emerge.agent.tool import Tool, tool
from emerge.exceptions import ToolError

logger = logging.getLogger(__name__)

_FRONTMATTER = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)


@dataclass(frozen=True, slots=True)
class Skill:
    name: str
    description: str
    body: str

    def summary(self) -> "Skill":
        """The skill without its body, for a list the model picks from."""
        return Skill(name=self.name, description=self.description, body="")


class SkillStore:
    """The skills of one agent, the markdown files of its folder, keyed by name in filename order."""

    def __init__(self, skills_dir: Path) -> None:
        self.skills_dir = Path(skills_dir)
        self._skills: dict[str, Skill] = {}
        for path in sorted(self.skills_dir.glob("*.md")):
            skill = _load(path)
            if skill is None:
                continue
            if skill.name in self._skills:
                logger.warning("duplicate skill name %r in %s; keeping the first", skill.name, path)
                continue
            self._skills[skill.name] = skill

    def list(self) -> list[Skill]:
        return [skill.summary() for skill in self._skills.values()]

    def get(self, name: str) -> Skill | None:
        return self._skills.get(name)

    def __contains__(self, name: object) -> bool:
        return name in self._skills

    def __len__(self) -> int:
        return len(self._skills)


def make_use_skill_tool(store: SkillStore) -> Tool | None:
    """The tool that loads one of `store`'s skills, its description listing them; None when there are none.

    Made when an agent starts, not at import: the skills it offers are the ones in the agent's folder then.
    """
    skills = store.list()
    if not skills:
        return None
    listing = "; ".join(f"{skill.name}: {skill.description}" for skill in skills)

    @tool(
        description=(
            "Load a skill: a written procedure for a recurring situation. Load one when its description "
            f"matches what you are about to do, then follow it. Available: {listing}"
        )
    )
    def use_skill(name: str) -> str:
        """Args:
        name: The skill's name.
        """
        skill = store.get(name)
        if skill is None:
            raise ToolError(f"no skill {name!r}; available: {', '.join(s.name for s in skills)}")
        return f"Skill {skill.name}:\n\n{skill.body}"

    return use_skill


def _load(path: Path) -> Skill | None:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        logger.warning("cannot read skill %s: %s", path, e)
        return None
    match = _FRONTMATTER.match(text)
    if match is None:
        logger.warning("skill %s has no YAML frontmatter", path)
        return None
    fields = _frontmatter(match.group(1))
    name = fields.get("name") or path.stem
    return Skill(name=name, description=fields.get("description", ""), body=text[match.end() :].strip())


def _frontmatter(block: str) -> dict[str, str]:
    """Flat `key: value` pairs only; indented lines continue the previous value."""
    fields: dict[str, str] = {}
    key: str | None = None
    for line in block.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if line[:1] in (" ", "\t") and key is not None:
            fields[key] = f"{fields[key]} {stripped}".strip()
            continue
        name, sep, value = line.partition(":")
        if not sep:
            continue
        key = name.strip()
        fields[key] = _unquote(value.strip())
    return fields


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value
