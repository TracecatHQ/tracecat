"""Resolve cloud and custom-provider catalog rows to bundled models.dev profiles."""

from __future__ import annotations

import functools
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import orjson

from tracecat.agent.bedrock import (
    BEDROCK_FOUNDATION_MODEL_METADATA_KEY,
    resolve_foundation_model_id,
)
from tracecat.agent.catalog.enums import ReasoningLevel

_MATCHING_DIR = Path(__file__).resolve().parents[1] / "platform_catalog_matching"
_BASE_MODELS_PATH = _MATCHING_DIR / "base_models.json"
_PROVIDERS_DIR = _MATCHING_DIR / "providers"

# Metadata keys populated from a resolved models.dev profile (stripped on retarget).
_DERIVED_FACT_KEYS = frozenset(
    {
        "base_model",
        "max_input_tokens",
        "max_output_tokens",
        "max_tokens",
        "reasoning_levels",
        "default_reasoning_level",
        "supports_function_calling",
        "supports_pdf_input",
        "supports_reasoning",
        "supports_response_schema",
        "supports_tool_choice",
        "supports_vision",
    }
)
_RATE_KEY_PREFIXES = (
    "input_cost_per_token",
    "output_cost_per_token",
    "cache_read_input_token_cost",
    "cache_creation_input_token_cost",
)
# Cross-region Bedrock inference profile prefixes (e.g. ``us.``, ``eu.``, ``global.``).
_BEDROCK_REGION_PREFIX_RE = re.compile(r"^(?:us|eu|apac|global|jp|au|ca)\.")
# Vertex publisher prefix (e.g. ``publishers/anthropic/models/claude-opus-4-6``).
_VERTEX_PUBLISHER_PREFIX_RE = re.compile(r"^publishers/[^/]+/models/")
# Version suffix with dash vs Vertex ``@`` (e.g. ``-20251001`` <-> ``@20251001``).
_DATE_SUFFIX_DASH_RE = re.compile(r"-(\d{8})$")
_DATE_SUFFIX_AT_RE = re.compile(r"@(\d{8})$")
# Azure OpenAI metadata key for a deployment's resolved underlying model ID.
AZURE_MODEL_ID_METADATA_KEY = "azure_model_id"


@dataclass(frozen=True, slots=True)
class ModelProfileFacts:
    """Resolved capabilities, limits, and reasoning metadata for one model."""

    name: str | None
    model_type: str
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

    @property
    def max_input_tokens(self) -> int | None:
        """Input cap, lowered when a separate input cap leaves room for max output."""
        context, input_limit, output = (
            self.context_window,
            self.input_limit,
            self.output_limit,
        )
        if (
            input_limit is None
            or context is None
            or output is None
            or output >= context
        ):
            return input_limit or context
        return min(input_limit, context - output)


@dataclass(frozen=True, slots=True)
class ResolvedModelProfile:
    """A resolved models.dev profile, optionally carrying provider-specific cloud prices."""

    base_model: str | None
    provider_model_id: str | None
    facts: ModelProfileFacts
    price: Mapping[str, float] | None = None


def _parse_reasoning_levels(raw: object) -> tuple[ReasoningLevel, ...] | None:
    if not isinstance(raw, list):
        return None
    levels: list[ReasoningLevel] = []
    for item in raw:
        if isinstance(item, str) and item in ReasoningLevel:
            levels.append(ReasoningLevel(item))
    return tuple(levels) if levels else None


def _parse_default_reasoning_level(raw: object) -> ReasoningLevel | None:
    if isinstance(raw, str) and raw in ReasoningLevel:
        return ReasoningLevel(raw)
    return None


def _opt_int(raw: object) -> int | None:
    return raw if isinstance(raw, int) and not isinstance(raw, bool) else None


def _str_tuple(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(item for item in raw if isinstance(item, str))


def _opt_str(raw: object) -> str | None:
    return raw if isinstance(raw, str) else None


def _facts_from_mapping(
    row: Mapping[str, Any], *, fallback: ModelProfileFacts | None = None
) -> ModelProfileFacts:
    def pick(key: str, default: object) -> object:
        return row[key] if key in row else default

    return ModelProfileFacts(
        name=_opt_str(pick("name", fallback.name if fallback else None)),
        model_type=str(pick("type", fallback.model_type if fallback else "chat")),
        context_window=_opt_int(
            pick("context_window", fallback.context_window if fallback else None)
        ),
        input_limit=_opt_int(
            pick("input_limit", fallback.input_limit if fallback else None)
        ),
        output_limit=_opt_int(
            pick("output_limit", fallback.output_limit if fallback else None)
        ),
        input_modalities=(
            _str_tuple(row["input_modalities"])
            if "input_modalities" in row
            else (fallback.input_modalities if fallback else ())
        ),
        output_modalities=(
            _str_tuple(row["output_modalities"])
            if "output_modalities" in row
            else (fallback.output_modalities if fallback else ())
        ),
        supports_tools=bool(
            pick("supports_tools", fallback.supports_tools if fallback else False)
        ),
        supports_tool_choice=bool(
            pick(
                "supports_tool_choice",
                fallback.supports_tool_choice if fallback else False,
            )
        ),
        supports_structured_output=bool(
            pick(
                "supports_structured_output",
                fallback.supports_structured_output if fallback else False,
            )
        ),
        supports_reasoning=bool(
            pick(
                "supports_reasoning",
                fallback.supports_reasoning if fallback else False,
            )
        ),
        reasoning_levels=(
            _parse_reasoning_levels(row["reasoning_levels"])
            if "reasoning_levels" in row
            else (fallback.reasoning_levels if fallback else None)
        ),
        default_reasoning_level=(
            _parse_default_reasoning_level(row["default_reasoning_level"])
            if "default_reasoning_level" in row
            else (fallback.default_reasoning_level if fallback else None)
        ),
    )


def _parse_price(raw: object) -> dict[str, float] | None:
    if not isinstance(raw, dict):
        return None
    prices: dict[str, float] = {}
    for key, value in raw.items():
        if (
            isinstance(key, str)
            and isinstance(value, int | float)
            and not isinstance(value, bool)
        ):
            prices[key] = float(value)
    return prices or None


@functools.cache
def load_base_models() -> Mapping[str, ModelProfileFacts]:
    """Load bundled canonical models.dev base models keyed by ``lab/model``."""
    raw = orjson.loads(_BASE_MODELS_PATH.read_bytes())
    if not isinstance(raw, dict):
        return {}
    return {
        model_id: _facts_from_mapping(entry)
        for model_id, entry in raw.items()
        if isinstance(model_id, str) and isinstance(entry, dict)
    }


@functools.cache
def _first_party_facts_by_base_model() -> Mapping[str, ModelProfileFacts]:
    """Index first-party provider facts by canonical ``base_model`` for fallback reasoning metadata."""
    by_base: dict[str, ModelProfileFacts] = {}
    base_models = load_base_models()
    labs = {base_id.partition("/")[0] for base_id in base_models}
    for lab in sorted(labs):
        path = _PROVIDERS_DIR / f"{lab}.json"
        if not path.is_file():
            continue
        raw = orjson.loads(path.read_bytes())
        models = raw.get("models") if isinstance(raw, dict) else None
        if not isinstance(models, list):
            continue
        for entry in models:
            if not isinstance(entry, dict):
                continue
            model_id = entry.get("id")
            raw_base = entry.get("base_model")
            base_id = (
                raw_base
                if isinstance(raw_base, str) and raw_base
                else (f"{lab}/{model_id}" if isinstance(model_id, str) else None)
            )
            if not base_id or base_id not in base_models or base_id in by_base:
                continue
            by_base[base_id] = _facts_from_mapping(entry, fallback=base_models[base_id])
    return by_base


def _with_first_party_reasoning_fallback(
    base_model: str | None, facts: ModelProfileFacts
) -> ModelProfileFacts:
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
    return ModelProfileFacts(
        name=facts.name,
        model_type=facts.model_type,
        context_window=facts.context_window,
        input_limit=facts.input_limit,
        output_limit=facts.output_limit,
        input_modalities=facts.input_modalities,
        output_modalities=facts.output_modalities,
        supports_tools=facts.supports_tools,
        supports_tool_choice=facts.supports_tool_choice,
        supports_structured_output=facts.supports_structured_output,
        supports_reasoning=facts.supports_reasoning,
        reasoning_levels=levels,
        default_reasoning_level=default_level,
    )


@functools.cache
def load_provider_matching_models(
    provider_slug: str,
) -> Mapping[str, ResolvedModelProfile]:
    """Load bundled provider matching rows keyed by provider model ID."""
    path = _PROVIDERS_DIR / f"{provider_slug}.json"
    if not path.is_file():
        return {}
    raw = orjson.loads(path.read_bytes())
    models = raw.get("models") if isinstance(raw, dict) else None
    if not isinstance(models, list):
        return {}
    base_models = load_base_models()
    resolved: dict[str, ResolvedModelProfile] = {}
    for entry in models:
        if not isinstance(entry, dict):
            continue
        model_id = entry.get("id")
        if not isinstance(model_id, str) or not model_id:
            continue
        base_id = entry.get("base_model")
        base_key = base_id if isinstance(base_id, str) and base_id else None
        base_facts = base_models.get(base_key) if base_key else None
        facts = _with_first_party_reasoning_fallback(
            base_key, _facts_from_mapping(entry, fallback=base_facts)
        )
        resolved[model_id] = ResolvedModelProfile(
            base_model=base_key,
            provider_model_id=model_id,
            facts=facts,
            price=_parse_price(entry.get("price")),
        )
    return resolved


@functools.cache
def _provider_models_lower_index(
    provider_slug: str,
) -> Mapping[str, ResolvedModelProfile]:
    return {
        model_id.lower(): profile
        for model_id, profile in load_provider_matching_models(provider_slug).items()
    }


@functools.cache
def _base_models_by_suffix() -> Mapping[str, tuple[str, ModelProfileFacts]]:
    """Map bare model suffix (part after ``lab/``) when unambiguous across labs."""
    by_suffix: dict[str, list[tuple[str, ModelProfileFacts]]] = {}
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


def _lookup_provider(provider_slug: str, candidate: str) -> ResolvedModelProfile | None:
    exact = load_provider_matching_models(provider_slug).get(candidate)
    if exact is not None:
        return exact
    return _provider_models_lower_index(provider_slug).get(candidate.lower())


def _non_empty_str(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _resolve_bedrock_profile(
    metadata: Mapping[str, Any],
) -> ResolvedModelProfile | None:
    """Resolve a Bedrock row: regional profile first (for regional pricing), else foundation ID."""
    candidates: list[str] = []
    for raw in (
        metadata.get("inference_profile_id"),
        resolve_foundation_model_id(metadata),
        metadata.get("model_id"),
    ):
        if value := _non_empty_str(raw):
            candidates.append(value)
    expanded: list[str] = []
    for candidate in candidates:
        expanded.append(candidate)
        stripped = _BEDROCK_REGION_PREFIX_RE.sub("", candidate)
        if stripped != candidate:
            expanded.append(stripped)
    for candidate in dict.fromkeys(expanded):
        if match := _lookup_provider("amazon-bedrock", candidate):
            return match
    return None


def _vertex_candidates(raw_id: str) -> list[str]:
    cleaned = _VERTEX_PUBLISHER_PREFIX_RE.sub("", raw_id)
    candidates = [cleaned]
    if "@" not in cleaned:
        candidates.append(f"{cleaned}@default")
        if _DATE_SUFFIX_DASH_RE.search(cleaned):
            candidates.append(_DATE_SUFFIX_DASH_RE.sub(r"@\1", cleaned))
    else:
        base_part, _, version = cleaned.partition("@")
        if version == "default":
            candidates.append(base_part)
        elif _DATE_SUFFIX_AT_RE.search(cleaned):
            candidates.append(_DATE_SUFFIX_AT_RE.sub(r"-\1", cleaned))
    return list(dict.fromkeys(candidates))


def _resolve_vertex_profile(
    metadata: Mapping[str, Any],
) -> ResolvedModelProfile | None:
    vertex_model = _non_empty_str(metadata.get("vertex_model"))
    if vertex_model is None:
        return None
    candidates = _vertex_candidates(vertex_model)
    for slug in ("google-vertex", "google-vertex-anthropic"):
        for candidate in candidates:
            if match := _lookup_provider(slug, candidate):
                return match
    # Unlisted Vertex model: fall back to base_models.json for limits/levels (no price).
    base_by_suffix = _base_models_by_suffix()
    for candidate in candidates:
        key = candidate.partition("@")[0].lower()
        if found := base_by_suffix.get(key):
            base_id, facts = found
            return ResolvedModelProfile(
                base_model=base_id,
                provider_model_id=None,
                facts=facts,
                price=None,
            )
    return None


def _resolve_azure_profile(
    model_provider: str,
    metadata: Mapping[str, Any],
    *,
    model_name: str | None = None,
) -> ResolvedModelProfile | None:
    candidates: list[str] = []
    if model_provider == "azure_ai":
        if ref := _non_empty_str(metadata.get("azure_ai_model_name")):
            candidates.append(ref)
    elif model_provider == "azure_openai":
        for raw in (
            metadata.get(AZURE_MODEL_ID_METADATA_KEY),
            metadata.get("deployment_name"),
            model_name,
        ):
            if ref := _non_empty_str(raw):
                candidates.append(ref)
    for candidate in dict.fromkeys(candidates):
        if match := _lookup_provider("azure", candidate):
            return match
    return None


def resolve_cloud_model_profile(
    model_provider: str,
    metadata: Mapping[str, Any],
    *,
    model_name: str | None = None,
) -> ResolvedModelProfile | None:
    """Resolve a Bedrock, Vertex AI, or Azure catalog row to its bundled models.dev profile."""
    match model_provider:
        case "bedrock":
            return _resolve_bedrock_profile(metadata)
        case "vertex_ai":
            return _resolve_vertex_profile(metadata)
        case "azure_ai" | "azure_openai":
            return _resolve_azure_profile(
                model_provider, metadata, model_name=model_name
            )
        case _:
            return None


def is_derived_catalog_fact_key(key: str) -> bool:
    """Whether ``key`` is a platform-derived model fact or pricing key."""
    return key in _DERIVED_FACT_KEYS or key.startswith(_RATE_KEY_PREFIXES)


def strip_derived_catalog_facts(metadata: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of ``metadata`` without derived facts or token rate keys."""
    return {
        key: value
        for key, value in metadata.items()
        if not is_derived_catalog_fact_key(key)
    }


def profile_to_catalog_metadata(
    profile: ResolvedModelProfile, *, include_price: bool = True
) -> dict[str, Any]:
    """Convert a resolved models.dev profile into LiteLLM-keyed catalog metadata."""
    facts = profile.facts
    result: dict[str, Any] = {
        "supports_function_calling": facts.supports_tools,
        "supports_pdf_input": "application/pdf" in facts.input_modalities,
        "supports_reasoning": facts.supports_reasoning,
        "supports_response_schema": facts.supports_structured_output,
        "supports_tool_choice": facts.supports_tool_choice,
        "supports_vision": any(
            modality == "image" or modality.startswith("image/")
            for modality in facts.input_modalities
        ),
    }
    if (max_input := facts.max_input_tokens) is not None and max_input > 0:
        result["max_input_tokens"] = max_input
    if facts.output_limit is not None and facts.output_limit > 0:
        result["max_output_tokens"] = facts.output_limit
        result["max_tokens"] = facts.output_limit
    if facts.reasoning_levels is not None:
        result["reasoning_levels"] = [level.value for level in facts.reasoning_levels]
    if facts.default_reasoning_level is not None:
        result["default_reasoning_level"] = facts.default_reasoning_level.value
    if profile.base_model is not None:
        result["base_model"] = profile.base_model
    if include_price and profile.price:
        result.update(profile.price)
    return result


def enrich_cloud_catalog_metadata(
    model_provider: str,
    metadata: Mapping[str, Any],
    *,
    model_name: str | None = None,
) -> dict[str, Any]:
    """Return ``metadata`` with stale derived facts replaced by the matched cloud profile."""
    cleaned = strip_derived_catalog_facts(metadata)
    profile = resolve_cloud_model_profile(
        model_provider, cleaned, model_name=model_name
    )
    if profile is None:
        return cleaned
    return {**cleaned, **profile_to_catalog_metadata(profile, include_price=True)}


def is_cloud_catalog_provider(model_provider: str) -> bool:
    """Whether ``model_provider`` is one of the managed cloud catalog providers."""
    return model_provider in {"bedrock", "vertex_ai", "azure_ai", "azure_openai"}


def is_bedrock_application_profile_arn(value: object) -> bool:
    """Whether ``value`` is a Bedrock application inference profile ARN."""
    return (
        isinstance(value, str)
        and value.startswith("arn:")
        and ":bedrock:" in value
        and ":application-inference-profile/" in value
    )


def needs_bedrock_profile_resolution(metadata: Mapping[str, Any]) -> bool:
    """Whether a Bedrock row references a profile ARN without a resolved foundation ID."""
    return (
        BEDROCK_FOUNDATION_MODEL_METADATA_KEY not in metadata
        and is_bedrock_application_profile_arn(metadata.get("inference_profile_id"))
    )
