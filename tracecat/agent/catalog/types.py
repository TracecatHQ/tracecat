"""Domain types for the agent model catalog."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Literal, NamedTuple, NotRequired, Self, TypedDict
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.reasoning import read_reasoning_levels


class ModelKey(NamedTuple):
    """Portable identity of a catalog model across deployments.

    ``catalog_id`` is a random per-environment UUID, so this pair is the stable
    identifier used to correlate an imported model with a local catalog row.
    """

    model_provider: str
    model_name: str


@dataclass(frozen=True, slots=True)
class ModelSelection:
    """An agent's model: its catalog row, or provider and name on legacy configs."""

    catalog_id: UUID | None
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


class ModelContextWindowWarning(BaseModel):
    """Advisory warning when a model's context window is below the recommended minimum."""

    model_config = ConfigDict(frozen=True)

    max_input_tokens: int
    recommended_min_tokens: int
    message: str


class RawPlatformCatalogEntry(BaseModel):
    """Model row from bundled platform_catalog.json (trust boundary)."""

    model_config = ConfigDict(extra="ignore", protected_namespaces=())

    model_provider: str = Field(min_length=1)
    model_name: str = Field(min_length=1)
    metadata: dict[str, Any] = Field(default_factory=dict)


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


BEDROCK_FOUNDATION_MODEL_METADATA_KEY = "foundation_model_id"
AZURE_MODEL_ID_METADATA_KEY = "azure_model_id"

# Ordered metadata keys naming the underlying provider model for matching each provider.
# Excludes derived ``base_model`` so stale enrichment never feeds back into matching.
MODEL_REFERENCE_METADATA_KEYS: dict[str, tuple[str, ...]] = {
    "bedrock": (
        "inference_profile_id",
        BEDROCK_FOUNDATION_MODEL_METADATA_KEY,
        "model_id",
    ),
    "azure_openai": (AZURE_MODEL_ID_METADATA_KEY, "deployment_name"),
    "azure_ai": ("azure_ai_model_name",),
    "vertex_ai": ("vertex_model",),
}
# Keys naming the underlying target model for request routing (foundation IDs beat ARNs;
# deployment names are excluded because they are customer aliases, not model IDs).
CLOUD_TARGET_MODEL_KEYS: dict[str, tuple[str, ...]] = {
    "bedrock": (
        BEDROCK_FOUNDATION_MODEL_METADATA_KEY,
        "base_model",
        "inference_profile_id",
        "model_id",
    ),
    "azure_openai": (AZURE_MODEL_ID_METADATA_KEY, "base_model"),
    "azure_ai": ("azure_ai_model_name", "base_model"),
    "vertex_ai": ("vertex_model", "base_model"),
}
_DEFAULT_MODEL_REFERENCE_KEYS: tuple[str, ...] = ("root", "id", "model_name")


def model_references(
    model_provider: str,
    metadata: Mapping[str, Any] | None,
    model_name: str | None = None,
) -> list[str]:
    """Return ordered, deduplicated non-empty model references for a catalog row."""
    meta = metadata or {}
    keys = MODEL_REFERENCE_METADATA_KEYS.get(
        model_provider, _DEFAULT_MODEL_REFERENCE_KEYS
    )
    refs: list[str] = []
    for raw in (*(meta.get(key) for key in keys), model_name):
        if isinstance(raw, str) and (cleaned := raw.strip()):
            refs.append(cleaned)
    return list(dict.fromkeys(refs))


# Standard LiteLLM-keyed fact columns written at discovery and preserved when enrichment fails.
STANDARD_SERVER_FACT_KEYS: tuple[str, ...] = (
    "max_input_tokens",
    "max_output_tokens",
    "supports_reasoning",
    "supports_vision",
    "reasoning_levels",
)

# Per-token pricing key prefixes stored on catalog metadata (base and ``_above_<N>k_tokens`` tiers).
TOKEN_RATE_METADATA_KEYS: tuple[str, ...] = (
    "input_cost_per_token",
    "output_cost_per_token",
    "output_cost_per_reasoning_token",
    "cache_read_input_token_cost",
    "cache_creation_input_token_cost",
)


def positive_int(value: object) -> int | None:
    """Return ``value`` if it is a positive non-bool ``int``, else ``None``."""
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool) and value > 0
        else None
    )


def has_image_input_modality(modalities: Iterable[object]) -> bool:
    """Whether an input-modality collection declares image / vision support."""
    return any(
        isinstance(modality, str)
        and (modality == "image" or modality.startswith("image/"))
        for modality in modalities
    )


class ModelMatchCandidateRead(BaseModel):
    """One bundled model entry (confirmed match or ranked suggestion) for a custom row."""

    match_id: str
    base_model: str | None = Field(default=None)
    provider_slug: str | None = Field(default=None)
    provider_name: str | None = Field(default=None)
    provider_model_id: str | None = Field(default=None)
    name: str | None = Field(default=None)
    score: float | None = Field(default=None)
    input_cost_per_token: float | None = Field(default=None)
    output_cost_per_token: float | None = Field(default=None)
    output_cost_per_reasoning_token: float | None = Field(default=None)
    has_long_context_pricing: bool = Field(default=False)
    max_input_tokens: int | None = Field(default=None)
    max_output_tokens: int | None = Field(default=None)
    reasoning_levels: list[ReasoningLevel] | None = Field(default=None)


@dataclass(frozen=True, slots=True, kw_only=True)
class CatalogModelFacts:
    """What a model's catalog row says of it: its limits, whether it reasons and
    reads images, the reasoning levels it accepts, and the one it runs by default.

    It reads any row: each fact is None when the row does not state it.
    """

    max_input_tokens: int | None = None
    max_output_tokens: int | None = None
    supports_reasoning: bool | None = None
    supports_vision: bool | None = None
    reasoning_levels: tuple[ReasoningLevel, ...] | None = None
    target_model_name: str | None = None
    """Provider model a cloud row reaches, or canonical base model for a confirmed match."""
    price_rates: Mapping[str, float] | None = None
    """Per-token list rates (including ``_above_<N>k_tokens`` tiers), or ``None`` if unpriced."""

    @classmethod
    def from_metadata(cls, metadata: Mapping[str, Any] | None) -> Self:
        row = metadata or {}

        def flag(key: str) -> bool | None:
            value = row.get(key)
            return value if isinstance(value, bool) else None

        return cls(
            max_input_tokens=positive_int(row.get("max_input_tokens")),
            max_output_tokens=positive_int(row.get("max_output_tokens")),
            supports_reasoning=flag("supports_reasoning"),
            supports_vision=flag("supports_vision"),
            reasoning_levels=read_reasoning_levels(metadata),
        )
