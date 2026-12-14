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

from tracecat.agent.catalog.cloud_matching import is_cloud_catalog_provider
from tracecat.agent.catalog.custom_matching import (
    ModelMatchCandidate,
    resolve_match_candidate,
    suggest_top_custom_model_match,
)
from tracecat.agent.catalog.enums import ModelMatchSource, ReasoningLevel
from tracecat.agent.catalog.lifecycle import read_platform_model_lifecycle
from tracecat.agent.catalog.model_lookup import get_context_window_warning
from tracecat.agent.catalog.server_facts import resolve_catalog_row_facts
from tracecat.agent.catalog.types import (
    CatalogModelFacts,
    ModelContextWindowWarning,
    ModelKey,
    ModelLifecycle,
    ModelLifecycleStatus,
)


class ModelLifecycleRead(ModelLifecycle):
    """Provider deprecation of a platform model, as of the request."""

    status: ModelLifecycleStatus


class ModelMatchCandidateRead(BaseModel):
    """One ranked bundled model suggestion (provider-specific when available) for a custom row."""

    match_id: str
    base_model: str | None = Field(default=None)
    provider_slug: str | None = Field(default=None)
    provider_name: str | None = Field(default=None)
    provider_model_id: str | None = Field(default=None)
    name: str | None = Field(default=None)
    score: float
    input_cost_per_token: float | None = Field(default=None)
    output_cost_per_token: float | None = Field(default=None)
    has_long_context_pricing: bool = Field(default=False)
    max_input_tokens: int | None = Field(default=None)
    max_output_tokens: int | None = Field(default=None)
    reasoning_levels: list[ReasoningLevel] | None = Field(default=None)

    @classmethod
    def from_candidate(
        cls, candidate: ModelMatchCandidate
    ) -> "ModelMatchCandidateRead":
        return cls(
            match_id=candidate.match_id,
            base_model=candidate.base_model,
            provider_slug=candidate.provider_slug,
            provider_name=candidate.provider_name,
            provider_model_id=candidate.provider_model_id,
            name=candidate.name,
            score=candidate.score,
            input_cost_per_token=candidate.input_cost_per_token,
            output_cost_per_token=candidate.output_cost_per_token,
            has_long_context_pricing=candidate.has_long_context_pricing,
            max_input_tokens=candidate.max_input_tokens,
            max_output_tokens=candidate.max_output_tokens,
            reasoning_levels=(
                list(candidate.reasoning_levels)
                if candidate.reasoning_levels is not None
                else None
            ),
        )


class AgentCatalogRead(BaseModel):
    """Single catalog model entry."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    custom_provider_id: UUID | None
    organization_id: UUID | None
    model_provider: str
    model_name: str
    model_metadata: dict[str, Any] | None
    matched_base_model: str | None = Field(default=None)
    matched_base_model_source: ModelMatchSource | None = Field(default=None)
    _cached_facts: CatalogModelFacts | None = PrivateAttr(default=None)

    def _resolved_facts(self) -> CatalogModelFacts:
        if self._cached_facts is None:
            self._cached_facts = resolve_catalog_row_facts(
                self.model_metadata,
                matched_base_model=self.matched_base_model,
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
    def default_reasoning_level(self) -> ReasoningLevel | None:
        """Default reasoning effort for the model; ``None`` when unstated."""
        return self._resolved_facts().default_reasoning_level

    @computed_field
    @property
    def context_window_warning(self) -> ModelContextWindowWarning | None:
        """Advisory warning when the model's context window is below the recommended minimum."""
        return get_context_window_warning(self.model_name, self._resolved_facts())

    @computed_field
    @property
    def matched_entry(self) -> ModelMatchCandidateRead | None:
        """Resolved details (provider and rates) for a user-confirmed custom-model match."""
        if not self.matched_base_model:
            return None
        candidate = resolve_match_candidate(self.matched_base_model)
        return (
            ModelMatchCandidateRead.from_candidate(candidate)
            if candidate is not None
            else None
        )

    @computed_field
    @property
    def suggested_match(self) -> ModelMatchCandidateRead | None:
        """Top unconfirmed bundled suggestion for an unmatched custom-provider row."""
        if (
            self.organization_id is None
            or is_cloud_catalog_provider(self.model_provider)
            or self.matched_base_model is not None
            or self.matched_base_model_source == ModelMatchSource.CLEARED
        ):
            return None
        candidate = suggest_top_custom_model_match(
            self.model_provider, self.model_name, self.model_metadata
        )
        return (
            ModelMatchCandidateRead.from_candidate(candidate)
            if candidate is not None
            else None
        )


class CatalogModelMatchRead(BaseModel):
    """Current confirmed bundled match and ranked suggestions for one custom-provider row."""

    catalog_id: UUID
    model_provider: str
    model_name: str
    matched_base_model: str | None = Field(default=None)
    matched_base_model_source: ModelMatchSource | None = Field(default=None)
    matched_entry: ModelMatchCandidateRead | None = Field(default=None)
    suggestions: list[ModelMatchCandidateRead] = Field(default_factory=list)


class CatalogModelMatchUpdate(BaseModel):
    """Confirm or change a custom-provider catalog row's bundled model match."""

    model_config = ConfigDict(extra="forbid")

    match_id: str = Field(min_length=1, max_length=255)


class AgentCatalogListResponse(BaseModel):
    """List catalog entries with pagination."""

    items: list[AgentCatalogRead]
    next_cursor: str | None = None


class WorkspaceAgentModelCandidate(AgentCatalogRead):
    """Catalog entry a workspace can pick, labelled with its custom provider."""

    custom_provider_name: str | None = None


class WorkspaceAgentModelRead(WorkspaceAgentModelCandidate):
    """Catalog entry a workspace can use, with its provider's runtime URL."""

    custom_provider_base_url: str | None = None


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
