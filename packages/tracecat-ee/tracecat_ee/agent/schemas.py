import uuid
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from tracecat.agent.catalog.enums import ReasoningLevel, StoredReasoningLevel
from tracecat.agent.common.types import (
    MCPServerConfig,
    read_enable_thinking_as_reasoning_effort,
)
from tracecat.agent.subagents import AgentSubagentsConfig
from tracecat.agent.types import OutputType
from tracecat.secrets.constants import DEFAULT_SECRETS_ENVIRONMENT

# ``extra="ignore"`` keeps Temporal activity replay working after the legacy
# ``use_workspace_credentials`` field was dropped — in-flight workflow history
# still carries the old key and pydantic will silently drop it rather than
# error.
_BASE_CONFIG = ConfigDict(extra="ignore")


class AgentActionArgs(BaseModel):
    model_config = _BASE_CONFIG

    user_prompt: str
    environment: str = Field(default=DEFAULT_SECRETS_ENVIRONMENT)
    model_name: str
    model_provider: str
    catalog_id: uuid.UUID | None = None

    @model_validator(mode="before")
    @classmethod
    def _unpack_model_selection(cls, values: Any) -> Any:
        """Accept a nested ``model: ModelSelection`` shape from registry kwargs.

        Registry templates now take one ``model`` kwarg bundling
        ``model_name`` / ``model_provider`` / ``catalog_id``. The DSL action
        args still store the three flat fields, so flatten the nested object
        here if it's present. The new ``model`` field wins over deprecated
        flat fields when both are provided.
        """
        if isinstance(values, dict):
            values = dict(values)
            nested = values.get("model")
            if isinstance(nested, BaseModel):
                nested = nested.model_dump(mode="python")
            if not isinstance(nested, dict):
                return values
            for key in ("model_name", "model_provider", "catalog_id"):
                if key in nested:
                    values[key] = nested[key]
        return values

    actions: list[str] | None = None
    mcp_servers: list[MCPServerConfig] | None = None
    instructions: str | None = None
    output_type: OutputType | None = None
    session_id: uuid.UUID | None = None
    model_settings: dict[str, Any] | None = None
    max_tool_calls: int | None = Field(
        default=None,
        ge=1,
        description="The maximum number of tool calls per agent run. None is unlimited.",
    )
    max_requests: int | None = Field(
        default=None,
        ge=1,
        description="The maximum number of model requests per agent run. None is unlimited.",
    )
    retries: int = 3
    reasoning_effort: StoredReasoningLevel = ReasoningLevel.HIGH
    base_url: str | None = None
    tool_approvals: dict[str, bool] | None = None
    tool_tunnels: dict[str, str] | None = None
    agents: AgentSubagentsConfig = Field(default_factory=AgentSubagentsConfig)

    @model_validator(mode="before")
    @classmethod
    def read_enable_thinking(cls, data: Any) -> Any:
        """Accept workflow args and activity results that older callers wrote."""
        return read_enable_thinking_as_reasoning_effort(data)

    @field_validator("agents", mode="before")
    @classmethod
    def default_null_agents(cls, value: object) -> object:
        return {} if value is None else value


class PresetAgentActionArgs(BaseModel):
    model_config = _BASE_CONFIG

    preset: str
    preset_version: int | None = None
    user_prompt: str
    environment: str = Field(default=DEFAULT_SECRETS_ENVIRONMENT)
    actions: list[str] | None = None
    instructions: str | None = None
    output_type: OutputType | None = None
    session_id: uuid.UUID | None = None
    max_tool_calls: int | None = Field(
        default=None,
        ge=1,
        description="The maximum number of tool calls per agent run. None is unlimited.",
    )
    max_requests: int | None = Field(
        default=None,
        ge=1,
        description="The maximum number of model requests per agent run. None is unlimited.",
    )
    # A Slack channel ID, or a linked user's email for a DM; see `ai.preset_agent`.
    channel: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def channel_starts_a_session(self) -> "PresetAgentActionArgs":
        if self.channel is not None and self.session_id is not None:
            raise ValueError("`channel` starts a new session; drop `session_id`")
        return self
