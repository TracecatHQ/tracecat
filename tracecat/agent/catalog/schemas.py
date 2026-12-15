"""Schemas for agent model catalog."""

from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    computed_field,
    model_validator,
)

from tracecat.agent.catalog.custom_matching import candidate_from_profile
from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.lifecycle import read_platform_model_lifecycle
from tracecat.agent.catalog.model_lookup import get_context_window_warning
from tracecat.agent.catalog.reasoning import effective_default_reasoning_level
from tracecat.agent.catalog.server_facts import (
    CatalogModelMatchResolution,
    MatchSource,
    resolve_catalog_model_match,
    resolve_catalog_row_facts,
)
from tracecat.agent.catalog.types import (
    CatalogModelFacts,
    ModelContextWindowWarning,
    ModelKey,
    ModelLifecycle,
    ModelLifecycleStatus,
    ModelMatchCandidateRead,
)


class ModelLifecycleRead(ModelLifecycle):
    """Provider deprecation of a platform model, as of the request."""

    status: ModelLifecycleStatus


class AgentCatalogRead(BaseModel):
    """Single catalog model entry."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    custom_provider_id: UUID | None
    organization_id: UUID | None
    model_provider: str
    model_name: str
    model_metadata: dict[str, Any] | None
    matched_model_id: str | None = Field(default=None)
    match_suggestions_dismissed: bool = Field(default=False)
    _cached_resolution: CatalogModelMatchResolution | None = PrivateAttr(default=None)
    _cached_facts: CatalogModelFacts | None = PrivateAttr(default=None)

    def _resolved_match(self) -> CatalogModelMatchResolution:
        if self._cached_resolution is None:
            self._cached_resolution = resolve_catalog_model_match(
                self.model_metadata,
                organization_id=self.organization_id,
                model_provider=self.model_provider,
                model_name=self.model_name,
                matched_model_id=self.matched_model_id,
                match_suggestions_dismissed=self.match_suggestions_dismissed,
            )
        return self._cached_resolution

    def _resolved_facts(self) -> CatalogModelFacts:
        if self._cached_facts is None:
            self._cached_facts = resolve_catalog_row_facts(
                self.model_metadata,
                organization_id=self.organization_id,
                model_provider=self.model_provider,
                model_name=self.model_name,
                matched_model_id=self.matched_model_id,
                match_suggestions_dismissed=self.match_suggestions_dismissed,
                resolution=self._resolved_match(),
            )
        return self._cached_facts

    @computed_field
    @property
    def lifecycle(self) -> ModelLifecycleRead | None:
        """Deprecation of a platform model; ``None`` while it is current."""
        if self.organization_id is not None:
            return None
        lifecycle = read_platform_model_lifecycle(
            ModelKey(self.model_provider, self.model_name), self.model_metadata
        )
        if lifecycle is None:
            return None
        return ModelLifecycleRead(
            **lifecycle.model_dump(), status=lifecycle.status_on()
        )

    @computed_field
    @property
    def reasoning_levels(self) -> list[ReasoningLevel] | None:
        """Reasoning efforts the model accepts; ``None`` when unknown."""
        facts = self._resolved_facts()
        return (
            list(facts.reasoning_levels) if facts.reasoning_levels is not None else None
        )

    @computed_field
    @property
    def default_reasoning_level(self) -> ReasoningLevel:
        """Default reasoning effort when a preset leaves it unset (medium, rounded to supported; off for non-reasoning)."""
        return effective_default_reasoning_level(
            self._resolved_facts().reasoning_levels
        )

    @computed_field
    @property
    def context_window_warning(self) -> ModelContextWindowWarning | None:
        """Advisory warning when the model's context window is below the recommended minimum."""
        return get_context_window_warning(self.model_name, self._resolved_facts())

    @computed_field
    @property
    def matched_entry(self) -> ModelMatchCandidateRead | None:
        """Effective active bundled match (user override or automatic match) for an org row."""
        profile = self._resolved_match().profile
        return candidate_from_profile(profile) if profile is not None else None

    @computed_field
    @property
    def match_source(self) -> MatchSource:
        """Provenance of the row's current match state: ``user``, ``auto``, or ``none``."""
        return self._resolved_match().source

    @computed_field
    @property
    def override_unavailable(self) -> bool:
        """True when a stored user override is no longer in the bundled catalog."""
        return self._resolved_match().override_unavailable


class CatalogModelMatchRead(BaseModel):
    """Active bundled match (override or automatic) and ranked override options for one org row."""

    catalog_id: UUID
    model_provider: str
    model_name: str
    matched_model_id: str | None = Field(default=None)
    match_source: MatchSource = Field(default="none")
    cleared_by_user: bool = Field(default=False)
    override_unavailable: bool = Field(default=False)
    matched_entry: ModelMatchCandidateRead | None = Field(default=None)
    suggestions: list[ModelMatchCandidateRead] = Field(default_factory=list)


class CatalogModelMatchUpdate(BaseModel):
    """Set a persistent bundled model match override on an org-scoped catalog row."""

    model_config = ConfigDict(extra="forbid")

    match_id: str = Field(min_length=1, max_length=255)


class AgentCatalogListResponse(BaseModel):
    """List catalog entries with pagination."""

    items: list[AgentCatalogRead]
    next_cursor: str | None = Field(default=None)


class WorkspaceAgentModelCandidate(AgentCatalogRead):
    """Catalog entry a workspace can pick, labelled with its custom provider."""

    custom_provider_name: str | None = Field(default=None)


class WorkspaceAgentModelRead(WorkspaceAgentModelCandidate):
    """Catalog entry a workspace can use, with its provider's runtime URL."""

    custom_provider_base_url: str | None = Field(default=None)


class WorkspaceAgentModelListResponse(BaseModel):
    """Models a workspace can use, and its default model."""

    items: list[WorkspaceAgentModelRead]
    default_catalog_id: UUID | None = Field(
        default=None,
        description="The organization's default model, if it is enabled for this workspace.",
    )
    has_org_default: bool = Field(
        default=False,
        description="Whether the organization has a default model, enabled here or not.",
    )
    workspace_subset_disabled: bool = Field(
        default=False,
        description="True when the workspace has a model subset and the organization has disabled every model in it.",
    )


class CloudCatalogModelBase(BaseModel):
    """Shared, user-supplied fields for a cloud catalog entry.

    Capability and cost hints (``max_input_tokens``, ``input_cost_per_token``,
    ``supports_*``, ``mode``, etc.) are platform-derived and not accepted from
    the client; they are populated by platform bootstrap or discovery jobs.
    """

    model_config = ConfigDict(extra="forbid")

    display_name: str | None = None


class BedrockCatalogCreate(CloudCatalogModelBase):
    """Bedrock catalog entry. Requires exactly one of inference_profile_id or model_id."""

    model_provider: Literal["bedrock"]
    model_name: str = Field(min_length=1, max_length=500)
    inference_profile_id: str | None = Field(default=None, min_length=1)
    model_id: str | None = Field(default=None, min_length=1)
    use_converse: bool = False

    @model_validator(mode="after")
    def _require_one_model_ref(self) -> "BedrockCatalogCreate":
        has_profile = self.inference_profile_id is not None
        has_model_id = self.model_id is not None
        if has_profile == has_model_id:
            raise ValueError("Provide exactly one of inference_profile_id or model_id")
        return self


class AzureOpenAICatalogCreate(CloudCatalogModelBase):
    """Azure OpenAI catalog entry."""

    model_provider: Literal["azure_openai"]
    model_name: str = Field(min_length=1, max_length=500)
    deployment_name: str = Field(min_length=1)


class AzureAICatalogCreate(CloudCatalogModelBase):
    """Azure AI catalog entry."""

    model_provider: Literal["azure_ai"]
    model_name: str = Field(min_length=1, max_length=500)
    azure_ai_model_name: str = Field(min_length=1)


class VertexAICatalogCreate(CloudCatalogModelBase):
    """Vertex AI catalog entry."""

    model_provider: Literal["vertex_ai"]
    model_name: str = Field(min_length=1, max_length=500)
    vertex_model: str = Field(min_length=1)


AgentCatalogCreate = Annotated[
    BedrockCatalogCreate
    | AzureOpenAICatalogCreate
    | AzureAICatalogCreate
    | VertexAICatalogCreate,
    Field(discriminator="model_provider"),
]


class BedrockCatalogUpdate(CloudCatalogModelBase):
    model_provider: Literal["bedrock"]
    inference_profile_id: str | None = Field(default=None, min_length=1)
    model_id: str | None = Field(default=None, min_length=1)
    use_converse: bool = False

    @model_validator(mode="after")
    def _require_one_model_ref(self) -> "BedrockCatalogUpdate":
        ref_fields = {"inference_profile_id", "model_id"}
        refs_sent = ref_fields & self.model_fields_set
        if not refs_sent:
            # use_converse-only update; model ref unchanged in DB
            return self
        has_profile = self.inference_profile_id is not None
        has_model_id = self.model_id is not None
        if has_profile and has_model_id:
            raise ValueError("Provide at most one of inference_profile_id or model_id")
        if not has_profile and not has_model_id:
            raise ValueError(
                "At least one of inference_profile_id or model_id must be non-null when updating model refs"
            )
        return self


class AzureOpenAICatalogUpdate(CloudCatalogModelBase):
    model_provider: Literal["azure_openai"]
    deployment_name: str = Field(min_length=1)


class AzureAICatalogUpdate(CloudCatalogModelBase):
    model_provider: Literal["azure_ai"]
    azure_ai_model_name: str = Field(min_length=1)


class VertexAICatalogUpdate(CloudCatalogModelBase):
    model_provider: Literal["vertex_ai"]
    vertex_model: str = Field(min_length=1)


AgentCatalogUpdate = Annotated[
    BedrockCatalogUpdate
    | AzureOpenAICatalogUpdate
    | AzureAICatalogUpdate
    | VertexAICatalogUpdate,
    Field(discriminator="model_provider"),
]
