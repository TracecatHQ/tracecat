"""Schemas for agent model catalog."""

from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, computed_field, model_validator

from tracecat.agent.catalog.lifecycle import read_model_lifecycle
from tracecat.agent.catalog.types import ModelLifecycle, ModelLifecycleStatus


class ModelLifecycleRead(ModelLifecycle):
    """Provider deprecation of a platform model, as of the request."""

    status: ModelLifecycleStatus


class AgentCatalogTokenRates(BaseModel):
    """USD per-token rates."""

    model_config = ConfigDict(extra="forbid")

    input_cost_per_token: float = Field(ge=0, le=1, allow_inf_nan=False)
    output_cost_per_token: float = Field(ge=0, le=1, allow_inf_nan=False)
    cache_read_input_token_cost: float | None = Field(
        default=None, ge=0, le=1, allow_inf_nan=False
    )
    cache_creation_input_token_cost: float | None = Field(
        default=None, ge=0, le=1, allow_inf_nan=False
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

    @computed_field
    @property
    def lifecycle(self) -> ModelLifecycleRead | None:
        """Deprecation of a platform model; ``None`` while it is current."""
        if self.organization_id is not None:
            return None
        if (lifecycle := read_model_lifecycle(self.model_metadata)) is None:
            return None
        return ModelLifecycleRead(
            **lifecycle.model_dump(), status=lifecycle.status_on()
        )


class AgentCatalogListResponse(BaseModel):
    """List catalog entries with pagination."""

    items: list[AgentCatalogRead]
    next_cursor: str | None = None


class AgentCatalogAdminRead(AgentCatalogRead):
    """Catalog entry with the negotiated rates only org admins may read."""

    customer_rates: AgentCatalogTokenRates | None = None

    @classmethod
    def from_catalog(
        cls,
        row: Any,
        *,
        customer_rates: AgentCatalogTokenRates | None = None,
    ) -> "AgentCatalogAdminRead":
        """Build an admin read schema from an ``AgentCatalog`` row and its rates."""
        return cls.model_validate(row).model_copy(
            update={"customer_rates": customer_rates}
        )


class AgentCatalogAdminListResponse(BaseModel):
    """Org-settings catalog entries, with negotiated rates, and pagination."""

    items: list[AgentCatalogAdminRead]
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

    Capability hints (``max_input_tokens``, ``supports_*``, ``mode``, etc.) are
    platform-derived and not accepted here. Token rates (both list rates and
    ``customer_rates`` overrides) are stored in ``agent_catalog_pricing``.
    """

    model_config = ConfigDict(extra="forbid")

    display_name: str | None = None
    customer_rates: AgentCatalogTokenRates | None = Field(
        default=None, description="Rates to store; on update, null clears them."
    )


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
