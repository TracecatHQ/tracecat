"""Public models for agentic execution."""

from __future__ import annotations as _annotations

import uuid
from typing import (
    Any,
    Literal,
    NotRequired,
    TypedDict,
)

from pydantic import BaseModel, ConfigDict, Field, model_validator

from tracecat.agent.bedrock import BedrockSubscriptionStatus
from tracecat.agent.session.enums import UserMessageOrigin
from tracecat.agent.types import AgentConfig, DeferredToolResults
from tracecat.chat.schemas import ChatMessage


class DefaultModelSelection(BaseModel):
    """Canonical default-model selection for an organization."""

    catalog_id: uuid.UUID
    model_name: str = Field(..., min_length=1, max_length=500)
    model_provider: str = Field(..., min_length=1, max_length=120)
    custom_provider_id: uuid.UUID | None = Field(default=None)


class BedrockSubscriptionRead(BaseModel):
    """AWS Marketplace subscription status for a Bedrock foundation model."""

    status: BedrockSubscriptionStatus
    checked_at: str


class DefaultModelSelectionUpdate(BaseModel):
    """Payload for updating the organization's default model selection."""

    catalog_id: uuid.UUID


class RunAgentArgs(BaseModel):
    # extra="ignore" keeps in-flight workflow history replayable after the
    # legacy ``use_workspace_credentials`` field was removed: Temporal
    # stores the old shape in history and Pydantic will silently drop the
    # stale key during deserialization.
    model_config = ConfigDict(extra="ignore")

    user_prompt: str
    """User prompt for the agent."""
    session_id: uuid.UUID
    """Session ID for the agent execution."""
    active_stream_id: uuid.UUID | None = None
    """Per-turn stream id (Redis key suffix). Minted at the HTTP layer at turn
    start and pinned here so the worker producer writes to the same per-turn key
    the reader joins. None for legacy executions that predate per-turn keys."""
    curr_run_id: uuid.UUID | None = None
    """Workflow run id for this turn. Pinned here so the producer tags persisted
    history rows with it, letting mid-turn loads hide the active run's partial
    rows. None for legacy executions."""
    origin: UserMessageOrigin = UserMessageOrigin.TRACECAT
    """Where the prompt entered the session, recorded on its history row. Only
    channel ingress sets ``channel``."""
    author_id: uuid.UUID | None = None
    """The prompt's author when it is not the role's user. Only channel
    ingress sets it, for a linked sender."""
    from_session_id: uuid.UUID | None = None
    """The agent session that sent the prompt, for a peer agent's message. Such
    a prompt has no person author."""
    config: AgentConfig | None = None
    """Configuration for the agent. Required if preset_slug is not provided."""
    preset_slug: str | None = None
    """Slug for the preset configuration (if using a preset)."""
    preset_version: int | None = None
    """Deprecated compatibility input. Preset execution uses the current head."""
    max_requests: int | None = None
    """Maximum number of requests for the agent."""
    max_tool_calls: int | None = None
    """Maximum number of tool calls for the agent."""
    timeout_seconds: int | None = None
    """Maximum active runtime for this run, clamped to the deployment
    ceiling; None inherits the default."""
    deferred_tool_results: DeferredToolResults | None = None
    """Results for deferred tool calls from a previous run (CE handshake)."""
    is_continuation: bool = False
    """If True, do not emit a new user message; continue prior run with deferred results."""

    @model_validator(mode="after")
    def validate_config_or_preset(self) -> RunAgentArgs:
        """Ensure either config or preset_slug is provided."""
        if self.config is None and self.preset_slug is None:
            raise ValueError("Either 'config' or 'preset_slug' must be provided")
        return self


class ModelConfig(BaseModel):
    name: str = Field(
        ...,
        description="The name of the model. This is used to identify the model in the "
        "system.",
        min_length=1,
        max_length=100,
    )
    provider: str = Field(
        ...,
        description="The provider of the model. This is used to determine which "
        "organization secret to use for this model.",
        min_length=1,
        max_length=100,
    )
    catalog_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "Optional catalog row backing this model selection. Populated "
            "for v2 org-scoped cloud/custom catalog rows; left ``None`` for "
            "platform (built-in) models that resolve credentials via "
            "``agent-{provider}-credentials``."
        ),
    )
    org_secret_name: str = Field(
        ...,
        description="The name of the organization secret to use for this model. "
        "This secret must be configured in the organization settings.",
        min_length=1,
        max_length=200,
    )
    secrets: ModelSecretConfig = Field(
        ...,
        description="The secrets to use for this model. This is used to determine "
        "which organization secret to use for this model.",
    )


class ModelSecretConfig(TypedDict):
    required: NotRequired[list[str]]
    optional: NotRequired[list[str]]


type ProviderAuthMethod = Literal["api_key", "workload_identity"]


class ProviderCredentialField(BaseModel):
    """Model for defining credential fields required by a provider."""

    key: str = Field(
        ...,
        description="The environment variable key for this credential",
        min_length=1,
        max_length=100,
    )
    label: str = Field(
        ...,
        description="Human-readable label for the field",
        min_length=1,
        max_length=200,
    )
    type: Literal["text", "password", "boolean"] = Field(
        ..., description="Input type: 'text', 'password', or 'boolean'"
    )
    description: str = Field(
        ...,
        description="Help text describing this credential",
        min_length=1,
        max_length=500,
    )
    required: bool = Field(default=True, description="Whether this field is required")
    default: str | None = Field(
        default=None,
        description="Default value pre-filled when no credential is stored yet",
        max_length=500,
    )
    auth_method: ProviderAuthMethod | None = Field(
        default=None,
        description="Authentication method this field belongs to; None for both",
    )


class ProviderCredentialConfig(BaseModel):
    """Model for provider credential configuration."""

    provider: str = Field(
        ..., description="The provider name", min_length=1, max_length=100
    )
    label: str = Field(
        ...,
        description="Human-readable label for the provider",
        min_length=1,
        max_length=200,
    )
    fields: list[ProviderCredentialField] = Field(
        ..., description="Required credential fields"
    )


class ProviderCredentialConfigRead(ProviderCredentialConfig):
    """Provider credential configuration with the organization's stored method."""

    supports_workload_identity: bool = Field(
        default=False,
        description="Whether the provider accepts workload identity federation",
    )
    auth_method: ProviderAuthMethod | None = Field(
        default=None,
        description="Stored authentication method; None when not configured",
    )


type JwksPasteFormat = Literal["document", "keys_array"]


class WorkloadIdentitySetupRead(BaseModel):
    """Values a provider needs to trust Tracecat-issued assertions."""

    issuer_url: str
    subject: str
    audience: str
    jwks_keys: list[dict[str, str]] = Field(
        ..., description="Public signing keys, without the JWKS wrapper"
    )
    jwks_paste_format: JwksPasteFormat | None = Field(
        ...,
        description=(
            "Whether inline JWKS paste expects a JWKS document or bare keys array;"
            " None when the provider only fetches keys from the issuer"
        ),
    )
    registration_hint: str = Field(
        ...,
        description="Provider-specific console instructions for registering this issuer",
    )


class ModelCredentialCreate(BaseModel):
    """Model for creating model credentials."""

    provider: str = Field(..., min_length=1, max_length=100)
    credentials: dict[str, str] = Field(
        ..., description="Provider-specific credentials (e.g., api_key)"
    )
    auth_method: ProviderAuthMethod | None = Field(
        default=None,
        description=(
            "Authentication method to save; defaults to the stored method, "
            "or api_key when none is stored"
        ),
    )


class ModelCredentialUpdate(BaseModel):
    """Model for updating model credentials."""

    credentials: dict[str, str] = Field(
        ..., description="Provider-specific credentials to update"
    )
    auth_method: ProviderAuthMethod | None = Field(
        default=None,
        description="Authentication method to save; defaults to the stored method",
    )


class RunUsage(BaseModel):
    """LLM usage associated with an agent run."""

    requests: int = 0
    """Number of requests made to the LLM API."""

    tool_calls: int = 0
    """Number of tool calls executed during the run."""

    input_tokens: int = 0
    """Total number of input tokens."""

    output_tokens: int = 0
    """Total number of output tokens."""


class AgentOutput(BaseModel):
    output: Any
    message_history: list[ChatMessage] | None = None
    duration: float
    usage: RunUsage | None = None
    session_id: uuid.UUID


class ToolFilters(BaseModel):
    actions: list[str] | None = None
    namespaces: list[str] | None = None
