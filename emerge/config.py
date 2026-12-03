import json
import shutil
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationError, model_validator

from emerge.exceptions import ConfigError

CONFIG_FILE = "config.json"


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ProviderConfig(_Section):
    """How to reach a provider: what every provider entry has."""

    base_url: str = Field(min_length=1)
    api_key: str = ""
    # Milliseconds without a single byte from the service before a connection counts as dead.
    # Heartbeats count, so a model may think as long as it likes on a streamed request; requests
    # without streaming hear nothing until the end and are not limited (see models/factory.py).
    timeout: float = Field(default=600000, gt=0)


class OpenAIOptions(_Section):
    # Responses API only. How much of the reasoning comes back as readable text: "auto", "concise"
    # or "detailed"; empty asks for none. The raw reasoning never comes back.
    reasoning_summary: str = "auto"


class ThinkingConfig(_Section):
    # "adaptive" lets Claude decide whether and how much to think, its depth set by reasoning_effort.
    type: Literal["adaptive", "disabled"] = "adaptive"
    # Whether thinking blocks carry a readable summary or come back empty (the default on newer
    # Claude models); billing is the same either way.
    display: Literal["summarized", "omitted"] = "summarized"


class AnthropicOptions(_Section):
    thinking: ThinkingConfig = ThinkingConfig()


class OpenAIProviderConfig(ProviderConfig):
    options: OpenAIOptions = OpenAIOptions()


class AnthropicProviderConfig(ProviderConfig):
    options: AnthropicOptions = AnthropicOptions()


class ProvidersConfig(_Section):
    """The providers that can be used, each with options only it understands.

    `model.provider` picks one. Both can stay configured, so switching providers is a one-word edit.
    """

    openai: OpenAIProviderConfig | None = None
    anthropic: AnthropicProviderConfig | None = None

    def get(self, name: str) -> OpenAIProviderConfig | AnthropicProviderConfig | None:
        return getattr(self, name) if name in type(self).model_fields else None


class ModelLimit(_Section):
    """What the model itself can take: its context window and its longest output. Never sent."""

    context: int = Field(gt=0)
    output: int = Field(gt=0)


class ModelOptions(_Section):
    """Call options every provider understands; each provider sends them under its own names."""

    temperature: float = Field(default=0.0, ge=0, le=2)
    max_output_tokens: int = Field(default=16384, gt=0)
    # How much the model thinks before answering; empty sends nothing.
    reasoning_effort: str = "medium"
    # Faster inference at a higher price; each api_mode sends its own parameter and supports its own tiers.
    speed: Literal["standard", "fast", "ultrafast"] = "standard"


class ModelConfig(_Section):
    provider: Literal["openai", "anthropic"]
    api_mode: Literal["chat_completions", "responses", "anthropic_messages"]
    name: str = Field(min_length=1)
    limit: ModelLimit
    options: ModelOptions = ModelOptions()

    @model_validator(mode="after")
    def _output_within_model_limit(self) -> "ModelConfig":
        if self.options.max_output_tokens > self.limit.output:
            raise ValueError(
                f"model.options.max_output_tokens ({self.options.max_output_tokens}) is above "
                f"model.limit.output ({self.limit.output}), the most this model can produce"
            )
        return self


class TurnLimits(_Section):
    # Per-turn budget. All fields default to None (no limit). Omit the entire
    # "limits" key from config.json to disable all limits.
    max_iterations: int | None = Field(default=None, gt=0)
    max_input_tokens: int | None = Field(default=None, gt=0)
    max_output_tokens_total: int | None = Field(default=None, gt=0)
    max_tool_calls: int | None = Field(default=None, gt=0)


class CompactionConfig(_Section):
    # How every agent's conversation is kept short (agent/context.py, `Compactor`), chosen for cost and speed.
    # A request whose input would pass at_tokens is compacted first; at most model.limit.context.
    at_tokens: int = Field(default=60000, gt=0)
    # The fewest tokens a compaction must free: each one costs a request that misses the provider's cache.
    min_freed_tokens: int = Field(default=20000, gt=0)
    # How many of the agent's last replies, each with what came back to it, compaction leaves as they are.
    keep_steps: int = Field(default=6, gt=0)


class AgentConfig(_Section):
    compaction: CompactionConfig = CompactionConfig()
    max_retries: int = Field(default=3, ge=0)
    limits: TurnLimits = TurnLimits()
    # The permission mode a conversation starts in (agent/permissions.py): "ask" makes a call that acts on
    # the real world wait for the user's approval, "full" runs every call at once. Shift+Tab or /permissions
    # in the TUI switches it for the conversation.
    permission_mode: Literal["ask", "full"] = "ask"


class RuntimeConfig(_Section):
    stop_timeout: float = Field(default=30, gt=0)


class WorkspaceConfig(_Section):
    providers: ProvidersConfig = ProvidersConfig()
    model: ModelConfig
    agent: AgentConfig = AgentConfig()
    runtime: RuntimeConfig = RuntimeConfig()
    nodes: list[str] = []

    _workspace: Path = PrivateAttr()

    @model_validator(mode="after")
    def _context_within_model_limit(self) -> "WorkspaceConfig":
        if self.agent.compaction.at_tokens > self.model.limit.context:
            raise ValueError(
                f"agent.compaction.at_tokens ({self.agent.compaction.at_tokens}) is above "
                f"model.limit.context ({self.model.limit.context}), the context window of the model"
            )
        return self

    # What every conversation of the workspace shares: the settings and the global memory. Each
    # conversation keeps everything else in its own folder, `sessions/<session_id>/` (see storage/artifacts.py).

    @property
    def workspace(self) -> Path:
        return self._workspace

    @property
    def config_path(self) -> Path:
        return self._workspace / CONFIG_FILE

    @property
    def agents_md(self) -> Path:
        return self._workspace / "AGENTS.md"

    @property
    def user_md(self) -> Path:
        return self._workspace / "USER.md"

    @property
    def memory_md(self) -> Path:
        """The global memory every agent is given, with the images it shows beside it (agent/memory.py)."""
        return self._workspace / "memory" / "MEMORY.md"


def _format_errors(error: ValidationError) -> str:
    lines = []
    for item in error.errors():
        field = ".".join(str(part) for part in item["loc"]) or "<root>"
        lines.append(f"  {field}: {item['msg']}")
    return "\n".join(lines)


DEFAULT_WORKSPACE = Path.home() / ".emerge" / "workspace"


def _template_dir() -> Path:
    # emerge/workspace_template/ is a sibling of this file inside the package
    return Path(__file__).resolve().parent / "workspace_template"


def init_workspace(workspace: Path | None = None) -> bool:
    """Copy the template workspace, the whole of emerge/workspace_template/, to the target path if it does not exist:
    the shared settings, and the global memory with its images. Conversations create their own folders under
    sessions/ as they start.

    Returns True if a new workspace was created, False if it already existed
    (in which case nothing is touched).
    """
    target = Path(workspace).expanduser().resolve() if workspace else DEFAULT_WORKSPACE
    if target.exists():
        return False
    shutil.copytree(_template_dir(), target)
    return True


def api_key_missing(config: WorkspaceConfig) -> bool:
    """Whether the chosen model provider has no key yet: none, or still the template's placeholder."""
    entry = config.providers.get(config.model.provider)
    if entry is None:
        return True
    try:
        template = json.loads((_template_dir() / CONFIG_FILE).read_text(encoding="utf-8"))
        placeholder = template.get("providers", {}).get(config.model.provider, {}).get("api_key")
    except (OSError, ValueError):
        placeholder = None
    return not entry.api_key.strip() or entry.api_key == placeholder


def load_config(workspace: Path | None = None) -> WorkspaceConfig:
    target = Path(workspace).expanduser().resolve() if workspace else DEFAULT_WORKSPACE
    path = target / CONFIG_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {path}") from None
    except json.JSONDecodeError as e:
        raise ConfigError(f"invalid JSON in {path}: line {e.lineno} column {e.colno}: {e.msg}") from None
    try:
        config = WorkspaceConfig.model_validate(data)
    except ValidationError as e:
        raise ConfigError(f"invalid config {path}:\n{_format_errors(e)}") from None
    config._workspace = target
    return config
