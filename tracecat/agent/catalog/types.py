"""Domain types for the agent model catalog."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import Enum, auto
from typing import Any, Literal, NamedTuple, NotRequired, Self, TypedDict
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from tracecat.agent.catalog.enums import PricingSource, ReasoningLevel
from tracecat.agent.catalog.reasoning import read_reasoning_levels


class ModelKey(NamedTuple):
    """Portable identity of a catalog model across deployments.

    ``catalog_id`` is a random per-environment UUID, so this pair is the stable
    identifier used to correlate an imported model with a local catalog row.
    """

    model_provider: str
    model_name: str


class ModelSelectionUpdate(TypedDict):
    """Fields a replacement rewrites on a run's model selection."""

    model_provider: str
    model_name: str
    catalog_id: UUID | None


@dataclass(frozen=True, slots=True)
class ModelReplacement:
    """Model a run moves to instead of the one it selected."""

    model_provider: str
    model_name: str
    catalog_id: UUID | None
    # Inline Literal: Temporal's dataclass decoder rejects ``type`` aliases.
    reason: Literal["retired"] = "retired"

    def selection_update(self) -> ModelSelectionUpdate:
        """Return the selection fields to overwrite, provider included."""
        return {
            "model_provider": self.model_provider,
            "model_name": self.model_name,
            "catalog_id": self.catalog_id,
        }


type ModelLifecycleStatus = Literal["deprecated", "retired"]


class ModelLifecycle(BaseModel):
    """Provider-announced deprecation of one model."""

    # Ignore unknown keys so older workers still read newer lifecycle data.
    model_config = ConfigDict(extra="ignore", frozen=True)

    deprecated_on: date | None = Field(default=None)
    retires_on: date
    replacement: str | None = Field(
        default=None,
        description="Same-provider catalog model that retired runs move to.",
    )

    def status_on(self, today: date | None = None) -> ModelLifecycleStatus:
        """Return ``retired`` from ``retires_on`` onward, else ``deprecated``."""
        today = today or datetime.now(UTC).date()
        return "retired" if today >= self.retires_on else "deprecated"

    def replacement_key(self, model_provider: str) -> ModelKey | None:
        """Return the replacement's identity; it shares the retired model's provider."""
        if self.replacement is None:
            return None
        return ModelKey(model_provider, self.replacement)


class RawRetiredModel(BaseModel):
    """Bundled ``retired`` entry: a model kept only for its lifecycle."""

    model_config = ConfigDict(extra="ignore", protected_namespaces=())

    model_provider: str = Field(min_length=1)
    model_name: str = Field(min_length=1)
    lifecycle: ModelLifecycle


class PlatformCatalogDocument(TypedDict):
    """Bundled ``platform_catalog.json``; entries are validated one at a time."""

    models: NotRequired[object]
    retired: NotRequired[object]


CloudProviderSlug = Literal["bedrock", "azure_openai", "azure_ai", "vertex_ai"]


@dataclass(frozen=True, slots=True)
class CloudTargetKey:
    """Cloud catalog metadata key and the runtime credential key it fills."""

    metadata_key: str
    credential_key: str
    # Names a provider model LiteLLM prices; changing it retargets the row.
    model_reference: bool = True


CLOUD_PROVIDER_TARGET_KEYS: dict[CloudProviderSlug, tuple[CloudTargetKey, ...]] = {
    "bedrock": (
        CloudTargetKey("inference_profile_id", "AWS_INFERENCE_PROFILE_ID"),
        CloudTargetKey("model_id", "AWS_MODEL_ID"),
        CloudTargetKey(
            "use_converse", "AWS_BEDROCK_USE_CONVERSE", model_reference=False
        ),
    ),
    # A deployment name is not a model LiteLLM can price.
    "azure_openai": (
        CloudTargetKey(
            "deployment_name", "AZURE_DEPLOYMENT_NAME", model_reference=False
        ),
    ),
    "azure_ai": (CloudTargetKey("azure_ai_model_name", "AZURE_AI_MODEL_NAME"),),
    "vertex_ai": (CloudTargetKey("vertex_model", "VERTEX_AI_MODEL"),),
}

# Metadata keys naming the provider model behind a cloud row, by provider.
MODEL_REFERENCE_METADATA_KEYS: dict[str, tuple[str, ...]] = {
    provider: model_keys
    for provider, target_keys in CLOUD_PROVIDER_TARGET_KEYS.items()
    if (
        model_keys := tuple(
            key.metadata_key for key in target_keys if key.model_reference
        )
    )
}


class Unchanged(Enum):
    """Sentinel for an update that leaves a row's customer rates as they are."""

    TOKEN = auto()


UNCHANGED = Unchanged.TOKEN


class PricingRowValues(TypedDict):
    """Row shape passed to ``insert(AgentCatalogPricing).values(...)``."""

    organization_id: UUID | None
    catalog_id: UUID
    source: PricingSource
    input_cost_per_token: Decimal
    output_cost_per_token: Decimal
    cache_read_input_token_cost: Decimal | None
    cache_creation_input_token_cost: Decimal | None
    long_context_threshold_tokens: int | None
    long_context_input_cost_per_token: Decimal | None
    long_context_output_cost_per_token: Decimal | None
    long_context_cache_read_input_token_cost: Decimal | None
    long_context_cache_creation_input_token_cost: Decimal | None


class AgentCatalogLongContextRates(BaseModel):
    """List USD per-token rates for every token of a call whose input exceeds the threshold.

    Input counts uncached, cache-read and cache-write tokens. A missing rate uses
    the base rate of the same token type; a missing cache rate finally uses the
    tier input rate.
    """

    model_config = ConfigDict(extra="forbid")

    threshold_tokens: int = Field(gt=0, le=2_147_483_647)
    input_cost_per_token: float = Field(ge=0, le=1, allow_inf_nan=False)
    output_cost_per_token: float | None = Field(
        default=None, ge=0, le=1, allow_inf_nan=False
    )
    cache_read_input_token_cost: float | None = Field(
        default=None, ge=0, le=1, allow_inf_nan=False
    )
    cache_creation_input_token_cost: float | None = Field(
        default=None, ge=0, le=1, allow_inf_nan=False
    )


class AgentCatalogCustomerLongContextRates(BaseModel):
    """Negotiated rates for the list long-context tier; a missing one uses the list tier rate."""

    model_config = ConfigDict(extra="forbid")

    input_cost_per_token: float | None = Field(
        default=None, ge=0, le=1, allow_inf_nan=False
    )
    output_cost_per_token: float | None = Field(
        default=None, ge=0, le=1, allow_inf_nan=False
    )
    cache_read_input_token_cost: float | None = Field(
        default=None, ge=0, le=1, allow_inf_nan=False
    )
    cache_creation_input_token_cost: float | None = Field(
        default=None, ge=0, le=1, allow_inf_nan=False
    )


class AgentCatalogBaseTokenRates(BaseModel):
    """USD per-token rates of calls below any long-context threshold."""

    model_config = ConfigDict(extra="forbid")

    input_cost_per_token: float = Field(ge=0, le=1, allow_inf_nan=False)
    output_cost_per_token: float = Field(ge=0, le=1, allow_inf_nan=False)
    cache_read_input_token_cost: float | None = Field(
        default=None, ge=0, le=1, allow_inf_nan=False
    )
    cache_creation_input_token_cost: float | None = Field(
        default=None, ge=0, le=1, allow_inf_nan=False
    )


class AgentCatalogTokenRates(AgentCatalogBaseTokenRates):
    """List USD per-token rates."""

    long_context: AgentCatalogLongContextRates | None = Field(
        default=None, description="Rates for calls whose input exceeds a threshold."
    )


class AgentCatalogCustomerRates(AgentCatalogBaseTokenRates):
    """Negotiated USD per-token rates, each overriding only its list counterpart."""

    long_context: AgentCatalogCustomerLongContextRates | None = Field(
        default=None,
        description="Rates for the list long-context tier; rejected when the list price has none.",
    )

    @field_validator("long_context")
    @classmethod
    def _drop_empty_tier(
        cls, tier: AgentCatalogCustomerLongContextRates | None
    ) -> AgentCatalogCustomerLongContextRates | None:
        # A tier without rates is stored and read back as no tier.
        return tier if tier and tier.model_dump(exclude_none=True) else None


class ModelProfile(AgentCatalogBaseTokenRates):
    """Facts a first-party platform row's metadata carries for metering and runtimes."""

    # Metadata also carries tier rates in ``*_above_*`` keys and capability flags.
    model_config = ConfigDict(extra="ignore", frozen=True)

    max_input_tokens: int = Field(gt=0)
    max_output_tokens: int = Field(gt=0)
    reasoning_levels: tuple[ReasoningLevel, ...] = Field(min_length=1)


@dataclass(frozen=True, slots=True, kw_only=True)
class CatalogModelFacts:
    """What a model's catalog row says of it: its limits, whether it reasons and
    reads images, and the reasoning levels it accepts.

    Unlike ``ModelProfile``, which first-party rows must satisfy, this reads any
    row: each fact is None when the row does not state it.
    """

    max_input_tokens: int | None = None
    max_output_tokens: int | None = None
    supports_reasoning: bool | None = None
    supports_vision: bool | None = None
    reasoning_levels: tuple[ReasoningLevel, ...] | None = None

    @classmethod
    def from_metadata(cls, metadata: Mapping[str, Any] | None) -> Self:
        row = metadata or {}

        def positive_int(key: str) -> int | None:
            match row.get(key):
                case int(value) if not isinstance(value, bool) and value > 0:
                    return value
                case _:
                    return None

        def flag(key: str) -> bool | None:
            value = row.get(key)
            return value if isinstance(value, bool) else None

        return cls(
            max_input_tokens=positive_int("max_input_tokens"),
            max_output_tokens=positive_int("max_output_tokens"),
            supports_reasoning=flag("supports_reasoning"),
            supports_vision=flag("supports_vision"),
            reasoning_levels=read_reasoning_levels(metadata),
        )


@dataclass(frozen=True, slots=True)
class CatalogCallPricing:
    """A catalog row's model reference and stored rates for one priced call."""

    catalog_id: UUID
    catalog_organization_id: UUID | None
    model_provider: str
    model_metadata: dict[str, Any]
    list_rates: AgentCatalogTokenRates | None
    customer_rates: AgentCatalogCustomerRates | None
