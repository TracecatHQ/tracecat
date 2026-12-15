"""Bundled models.dev snapshot loading and conversion to LiteLLM-keyed catalog metadata."""

from __future__ import annotations

import functools
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

import orjson
from pydantic import BaseModel, ConfigDict

from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.types import CatalogModelFacts, has_image_input_modality
from tracecat.agent.usage.pricing import is_priceable_rates, validate_rate_value

_MATCHING_DIR = Path(__file__).resolve().parents[1] / "platform_catalog_matching"
_BASE_MODELS_PATH = _MATCHING_DIR / "base_models.json"
_PROVIDERS_DIR = _MATCHING_DIR / "providers"


class ModelFacts(BaseModel):
    """What the catalog keeps about a model; every field is present, null when unstated."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str | None
    # models.dev's model type, such as chat, embedding or image.
    type: str
    context_window: int | None
    input_limit: int | None
    output_limit: int | None
    input_modalities: tuple[str, ...]
    output_modalities: tuple[str, ...]
    supports_tools: bool
    supports_tool_choice: bool
    supports_structured_output: bool
    supports_reasoning: bool
    reasoning_levels: tuple[ReasoningLevel, ...] | None
    default_reasoning_level: ReasoningLevel | None


_MODEL_FACT_KEYS = frozenset(ModelFacts.model_fields)


@dataclass(frozen=True, slots=True)
class ResolvedModelProfile:
    """A resolved models.dev profile, optionally carrying provider-specific rates."""

    base_model: str | None
    provider_model_id: str | None
    facts: ModelFacts
    price: Mapping[str, float] | None = None
    provider_slug: str | None = None
    provider_name: str | None = None

    @property
    def match_id(self) -> str:
        """Unique candidate identifier used in API/UI selection."""
        if self.provider_slug and self.provider_model_id:
            return f"{self.provider_slug}:{self.provider_model_id}"
        if self.base_model is None:
            raise ValueError("ResolvedModelProfile requires provider or base_model ID")
        return self.base_model

    @property
    def stored_override_key(self) -> str:
        """Snapshot-resilient key stored on ``agent_catalog.matched_model_id``.

        Encodes ``provider_slug|base_model|provider_model_id`` when both provider
        and canonical base model are known so overrides survive provider model ID
        renames across snapshot updates while preserving exact variant selections.
        """
        if self.provider_slug and self.base_model:
            if self.provider_model_id:
                return (
                    f"{self.provider_slug}|{self.base_model}|{self.provider_model_id}"
                )
            return f"{self.provider_slug}|{self.base_model}"
        return self.match_id


_CONDITIONAL_PRICE_KEYS = frozenset({"schedule", "input_image_rates", "thinking_rates"})
MATCHABLE_MODEL_TYPES = frozenset({"chat", "embedding"})
_LAB_TO_PROVIDER_SLUG: dict[str, str] = {
    "amazon": "amazon-bedrock",
    "microsoft": "azure",
    "fireworks": "fireworks-ai",
    "together": "togetherai",
}
_ROW_PROVIDER_TO_SLUGS: dict[str, frozenset[str]] = {
    "openrouter": frozenset({"openrouter"}),
    "bedrock": frozenset({"amazon-bedrock"}),
    "vertex_ai": frozenset({"google-vertex", "google-vertex-anthropic"}),
    "azure_ai": frozenset({"azure"}),
    "azure_openai": frozenset({"azure"}),
    "anthropic": frozenset({"anthropic"}),
    "openai": frozenset({"openai"}),
    "gemini": frozenset({"google"}),
    "mistral": frozenset({"mistral"}),
}
REFERENCE_HOST_SLUGS: tuple[str, ...] = (
    "openrouter",
    "amazon-bedrock",
    "google-vertex",
    "google-vertex-anthropic",
    "azure",
)
_REFERENCE_HOST_RANK: dict[str, int] = {
    slug: idx for idx, slug in enumerate(REFERENCE_HOST_SLUGS)
}
EXACT_PROVIDER_TIER = 0
ORIGIN_LAB_TIER = 1
REFERENCE_HOST_TIER = 2
RESELLER_TIER = 3


class ProviderRank(NamedTuple):
    """Unified provider-tier ranking shared across auto-match, search, and override fallback."""

    is_reseller: int
    pricing_tier: int
    provider_tier: int
    ref_host_rank: int
    exact_model_id: int
    provider_slug: str
    provider_model_id: str


def effective_profile_price_rates(
    profile: ResolvedModelProfile,
) -> dict[str, float] | None:
    """Return priceable per-token rates for ``profile`` (embedding input-only sets output=0)."""
    if not profile.price:
        return None
    rates = dict(profile.price)
    if profile.facts.type == "embedding" and "output_cost_per_token" not in rates:
        rates["output_cost_per_token"] = 0.0
    return rates if is_priceable_rates(rates) else None


def provider_tier(
    profile_slug: str | None,
    *,
    base_model: str | None,
    row_provider: str | None = None,
) -> int:
    """Structural provider tier shared by picker ranking, search, and auto-match.

    0 = exact provider match (e.g. OpenRouter row -> openrouter)
    1 = origin lab (e.g. anthropic/* -> anthropic, openai/* -> openai)
    2 = reference hosts (openrouter, amazon-bedrock, google-vertex*, azure)
    3 = other resellers (manual override only; never auto-applied)
    """
    if not profile_slug:
        return RESELLER_TIER
    if row_provider and profile_slug in _ROW_PROVIDER_TO_SLUGS.get(
        row_provider, frozenset()
    ):
        return EXACT_PROVIDER_TIER
    if base_model:
        lab = base_model.partition("/")[0]
        canonical = _LAB_TO_PROVIDER_SLUG.get(lab, lab)
        if profile_slug == canonical:
            return ORIGIN_LAB_TIER
    if profile_slug in _REFERENCE_HOST_RANK:
        return REFERENCE_HOST_TIER
    return RESELLER_TIER


def provider_rank(
    profile: ResolvedModelProfile,
    *,
    row_provider: str | None = None,
    raw_model_name: str | None = None,
) -> ProviderRank:
    """Rank ``profile`` by provider tier, priceability, reference-host order, and ID."""
    slug = profile.provider_slug or ""
    tier = provider_tier(
        profile.provider_slug,
        base_model=profile.base_model,
        row_provider=row_provider,
    )
    if effective_profile_price_rates(profile) is not None:
        pricing_tier = 0
    elif profile.provider_slug is not None:
        pricing_tier = 1
    else:
        pricing_tier = 2
    exact_id = (
        0
        if raw_model_name
        and profile.provider_model_id
        and profile.provider_model_id.lower() == raw_model_name.lower()
        else 1
    )
    return ProviderRank(
        is_reseller=0 if tier <= REFERENCE_HOST_TIER else 1,
        pricing_tier=pricing_tier,
        provider_tier=tier,
        ref_host_rank=_REFERENCE_HOST_RANK.get(slug, len(REFERENCE_HOST_SLUGS)),
        exact_model_id=exact_id,
        provider_slug=slug,
        provider_model_id=profile.provider_model_id or profile.base_model or "",
    )


def max_input_tokens(facts: ModelFacts) -> int | None:
    """The input cap, lowered so a stated input cap leaves room for a full answer.

    Only a separate input cap is lowered: models.dev gives some models an
    output cap equal to the whole context, which shares the window instead.
    """
    context, input_limit, output = (
        facts.context_window,
        facts.input_limit,
        facts.output_limit,
    )
    if input_limit is None or context is None or output is None or output >= context:
        return input_limit or context
    return min(input_limit, context - output)


def catalog_facts_from_model_facts(
    facts: ModelFacts,
    *,
    price_rates: Mapping[str, float] | None = None,
    target_model_name: str | None = None,
) -> CatalogModelFacts:
    """Project bundled ``ModelFacts`` into runtime ``CatalogModelFacts``."""
    return CatalogModelFacts(
        max_input_tokens=max_input_tokens(facts),
        max_output_tokens=facts.output_limit,
        supports_reasoning=facts.supports_reasoning,
        supports_vision=has_image_input_modality(facts.input_modalities),
        reasoning_levels=facts.reasoning_levels,
        target_model_name=target_model_name,
        price_rates=dict(price_rates) if price_rates else None,
    )


def catalog_facts_to_metadata(facts: CatalogModelFacts) -> dict[str, Any]:
    """Serialize non-null ``CatalogModelFacts`` fields under standard catalog metadata keys."""
    metadata: dict[str, Any] = {}
    if facts.max_input_tokens is not None and facts.max_input_tokens > 0:
        metadata["max_input_tokens"] = facts.max_input_tokens
    if facts.max_output_tokens is not None and facts.max_output_tokens > 0:
        metadata["max_output_tokens"] = facts.max_output_tokens
    if facts.supports_reasoning is not None:
        metadata["supports_reasoning"] = facts.supports_reasoning
    if facts.supports_vision is not None:
        metadata["supports_vision"] = facts.supports_vision
    if facts.reasoning_levels is not None:
        metadata["reasoning_levels"] = [level.value for level in facts.reasoning_levels]
    return metadata


def catalog_metadata_from_facts(
    facts: ModelFacts,
    *,
    prices: Mapping[str, float] | None = None,
    base_model: str | None = None,
) -> dict[str, Any]:
    """Convert ``ModelFacts`` into LiteLLM-keyed catalog metadata."""
    core = catalog_facts_from_model_facts(facts)
    metadata = catalog_facts_to_metadata(core)
    if core.max_output_tokens is not None and core.max_output_tokens > 0:
        metadata["max_tokens"] = core.max_output_tokens
    metadata.update(
        {
            "supports_function_calling": facts.supports_tools,
            "supports_pdf_input": "application/pdf" in facts.input_modalities,
            "supports_response_schema": facts.supports_structured_output,
            "supports_tool_choice": facts.supports_tool_choice,
        }
    )
    if base_model is not None:
        metadata["base_model"] = base_model
    if prices:
        metadata.update(prices)
    return metadata


def non_empty_str(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _validate_provider_facts(
    entry: Mapping[str, Any], *, fallback: ModelFacts | None = None
) -> ModelFacts:
    """Validate bundled snapshot fact fields loudly, merging onto ``fallback`` when given."""
    fact_fields = {k: v for k, v in entry.items() if k in _MODEL_FACT_KEYS}
    if fallback is not None:
        merged: dict[str, Any] = fallback.model_dump()
        merged.update(fact_fields)
        return ModelFacts.model_validate(merged)
    return ModelFacts.model_validate(fact_fields)


def _parse_price(raw: object) -> dict[str, float] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError(
            f"Expected price mapping in bundled snapshot, got {type(raw).__name__}"
        )
    if any(key in _CONDITIONAL_PRICE_KEYS for key in raw):
        # The runtime prices only flat per-token rates; leave conditional entries unpriced.
        return None
    prices: dict[str, float] = {}
    for key, value in raw.items():
        validated = validate_rate_value(value) if isinstance(key, str) else None
        if validated is None:
            raise ValueError(
                f"Malformed price entry {key!r}: {value!r} in bundled snapshot"
            )
        prices[key] = float(validated)
    return prices or None


@functools.cache
def load_base_models() -> Mapping[str, ModelFacts]:
    """Load bundled canonical models.dev base models keyed by ``lab/model``."""
    raw = orjson.loads(_BASE_MODELS_PATH.read_bytes())
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in {_BASE_MODELS_PATH}")
    models: dict[str, ModelFacts] = {}
    for model_id, entry in raw.items():
        if not isinstance(entry, dict):
            raise ValueError(
                f"Expected model dict for {model_id!r} in {_BASE_MODELS_PATH}, "
                f"got {type(entry).__name__}"
            )
        models[str(model_id)] = _validate_provider_facts(entry)
    return models


@functools.cache
def _first_party_facts_by_base_model() -> Mapping[str, ModelFacts]:
    """Index first-party provider facts by canonical ``base_model`` for fallback reasoning metadata."""
    by_base: dict[str, ModelFacts] = {}
    base_models = load_base_models()
    labs = {base_id.partition("/")[0] for base_id in base_models}
    for lab in sorted(labs):
        path = _PROVIDERS_DIR / f"{lab}.json"
        if not path.is_file():
            continue
        raw = orjson.loads(path.read_bytes())
        models = raw.get("models") if isinstance(raw, dict) else None
        if not isinstance(models, list):
            raise ValueError(f"Expected models list in {path}")
        for entry in models:
            if not isinstance(entry, dict):
                raise ValueError(f"Expected model dict in {path}")
            model_id = entry.get("id")
            raw_base = entry.get("base_model")
            base_id = (
                raw_base
                if isinstance(raw_base, str) and raw_base
                else (f"{lab}/{model_id}" if isinstance(model_id, str) else None)
            )
            if not base_id or base_id not in base_models or base_id in by_base:
                continue
            by_base[base_id] = _validate_provider_facts(
                entry, fallback=base_models[base_id]
            )
    return by_base


def _with_first_party_reasoning_fallback(
    base_model: str | None, facts: ModelFacts
) -> ModelFacts:
    """Fill unstated reasoning levels/default from the canonical lab provider entry."""
    if base_model is None or (
        facts.reasoning_levels is not None and facts.default_reasoning_level is not None
    ):
        return facts
    first_party = _first_party_facts_by_base_model().get(base_model)
    if first_party is None:
        return facts
    levels = (
        facts.reasoning_levels
        if facts.reasoning_levels is not None
        else first_party.reasoning_levels
    )
    default_level = facts.default_reasoning_level
    if (
        default_level is None
        and first_party.default_reasoning_level is not None
        and (levels is None or first_party.default_reasoning_level in levels)
    ):
        default_level = first_party.default_reasoning_level
    if (
        levels == facts.reasoning_levels
        and default_level == facts.default_reasoning_level
    ):
        return facts
    return facts.model_copy(
        update={
            "reasoning_levels": levels,
            "default_reasoning_level": default_level,
        }
    )


@functools.cache
def list_provider_slugs() -> tuple[str, ...]:
    """All bundled provider file slugs in deterministic order."""
    return tuple(sorted(path.stem for path in _PROVIDERS_DIR.glob("*.json")))


@functools.cache
def _provider_slug_set() -> frozenset[str]:
    return frozenset(list_provider_slugs())


@functools.cache
def load_provider_matching_models(
    provider_slug: str,
) -> Mapping[str, ResolvedModelProfile]:
    """Load bundled provider matching rows keyed by provider model ID."""
    if provider_slug not in _provider_slug_set():
        return {}
    path = _PROVIDERS_DIR / f"{provider_slug}.json"
    if not path.is_file():
        return {}
    raw = orjson.loads(path.read_bytes())
    models = raw.get("models") if isinstance(raw, dict) else None
    if not isinstance(models, list):
        raise ValueError(f"Expected models list in {path}")
    provider_info = raw.get("provider") if isinstance(raw, dict) else None
    provider_name = (
        non_empty_str(provider_info.get("name"))
        if isinstance(provider_info, Mapping)
        else None
    ) or provider_slug
    base_models = load_base_models()
    resolved: dict[str, ResolvedModelProfile] = {}
    for entry in models:
        if not isinstance(entry, dict):
            raise ValueError(f"Expected model dict in {path}")
        model_id = entry.get("id")
        if not isinstance(model_id, str) or not model_id:
            raise ValueError(f"Missing model id in {path}")
        base_id = entry.get("base_model")
        if isinstance(base_id, str) and base_id:
            base_key: str | None = base_id
        else:
            inferred = f"{provider_slug}/{model_id}"
            base_key = inferred if inferred in base_models else None
        base_facts = base_models.get(base_key) if base_key else None
        facts = _with_first_party_reasoning_fallback(
            base_key, _validate_provider_facts(entry, fallback=base_facts)
        )
        resolved[model_id] = ResolvedModelProfile(
            base_model=base_key,
            provider_model_id=model_id,
            facts=facts,
            price=_parse_price(entry.get("price")),
            provider_slug=provider_slug,
            provider_name=provider_name,
        )
    return resolved


@functools.cache
def load_all_matchable_provider_profiles() -> tuple[ResolvedModelProfile, ...]:
    """All bundled chat and embedding provider entries across every provider file."""
    profiles: list[ResolvedModelProfile] = []
    for slug in list_provider_slugs():
        for profile in load_provider_matching_models(slug).values():
            if profile.facts.type in MATCHABLE_MODEL_TYPES:
                profiles.append(profile)
    return tuple(profiles)


@functools.cache
def provider_profiles_by_base_model() -> Mapping[str, tuple[ResolvedModelProfile, ...]]:
    """Map canonical ``lab/model`` to every bundled matchable provider entry referencing it."""
    grouped: dict[str, list[ResolvedModelProfile]] = {}
    for profile in load_all_matchable_provider_profiles():
        if profile.base_model:
            grouped.setdefault(profile.base_model, []).append(profile)
    return {base_id: tuple(entries) for base_id, entries in grouped.items()}


def _lookup_provider_by_base_model(
    provider_slug: str, base_model: str
) -> ResolvedModelProfile | None:
    """Fallback lookup for a stable override key when a provider renamed a model ID."""
    candidates = [
        profile
        for profile in provider_profiles_by_base_model().get(base_model, ())
        if profile.provider_slug == provider_slug
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda p: (provider_rank(p), len(p.provider_model_id or "")))
    return candidates[0]


def resolve_match_target_profile(match_id: str) -> ResolvedModelProfile | None:
    """Resolve a stored or submitted match target into its bundled profile.

    Accepts:
    - Stable override keys: ``provider_slug|base_model|provider_model_id`` or
      ``provider_slug|base_model`` (tries exact model ID first, then falls back
      to ``(provider_slug, base_model)`` across snapshot churn).
    - Direct candidate IDs: ``provider_slug:provider_model_id``.
    - Canonical unpriced base models: ``lab/model``.
    """
    text = match_id.strip()
    if not text:
        return None
    if "|" in text:
        parts = text.split("|")
        if len(parts) not in (2, 3):
            return None
        provider_slug = parts[0].strip()
        base_model = parts[1].strip()
        provider_model_id = parts[2].strip() if len(parts) == 3 else ""
        if (
            not provider_slug
            or not base_model
            or provider_slug not in _provider_slug_set()
        ):
            return None
        if provider_model_id:
            if exact := lookup_provider_profile(provider_slug, provider_model_id):
                return exact
        return _lookup_provider_by_base_model(provider_slug, base_model)
    if ":" in text:
        provider_slug, _, provider_model_id = text.partition(":")
        if (
            not provider_slug
            or not provider_model_id
            or provider_slug not in _provider_slug_set()
        ):
            return None
        return lookup_provider_profile(provider_slug, provider_model_id)
    return resolve_base_model_profile(text)


@functools.cache
def _provider_models_lower_index(
    provider_slug: str,
) -> Mapping[str, ResolvedModelProfile]:
    if provider_slug not in _provider_slug_set():
        return {}
    return {
        model_id.lower(): profile
        for model_id, profile in load_provider_matching_models(provider_slug).items()
    }


@functools.cache
def base_models_by_suffix() -> Mapping[str, tuple[str, ModelFacts]]:
    """Map bare model suffix (part after ``lab/``) when unambiguous across labs."""
    by_suffix: dict[str, list[tuple[str, ModelFacts]]] = {}
    for base_id, facts in load_base_models().items():
        suffix = base_id.partition("/")[2].lower()
        if suffix:
            by_suffix.setdefault(suffix, []).append((base_id, facts))
    return {
        suffix: matches[0] for suffix, matches in by_suffix.items() if len(matches) == 1
    }


def resolve_base_model_profile(base_model_id: str) -> ResolvedModelProfile | None:
    """Look up a canonical ``lab/model`` ID in bundled ``base_models.json``."""
    base_models = load_base_models()
    if facts := base_models.get(base_model_id):
        return ResolvedModelProfile(
            base_model=base_model_id,
            provider_model_id=None,
            facts=_with_first_party_reasoning_fallback(base_model_id, facts),
            price=None,
        )
    return None


def lookup_provider_profile(
    provider_slug: str, candidate: str
) -> ResolvedModelProfile | None:
    if provider_slug not in _provider_slug_set():
        return None
    exact = load_provider_matching_models(provider_slug).get(candidate)
    if exact is not None:
        return exact
    return _provider_models_lower_index(provider_slug).get(candidate.lower())
