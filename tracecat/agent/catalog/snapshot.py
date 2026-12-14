"""Bundled models.dev snapshot loading and conversion to LiteLLM-keyed catalog metadata."""

from __future__ import annotations

import functools
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import orjson
from pydantic import BaseModel, ConfigDict

from tracecat.agent.catalog.enums import ReasoningLevel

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


@dataclass(frozen=True, slots=True)
class ResolvedModelProfile:
    """A resolved models.dev profile, optionally carrying provider-specific cloud prices."""

    base_model: str | None
    provider_model_id: str | None
    facts: ModelFacts
    price: Mapping[str, float] | None = None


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


def catalog_metadata_from_facts(
    facts: ModelFacts,
    *,
    prices: Mapping[str, float] | None = None,
    model_provider: str | None = None,
    base_model: str | None = None,
    release_date: str | None = None,
    include_display_name: bool = False,
    include_null_limits: bool = False,
) -> dict[str, Any]:
    """Convert ``ModelFacts`` into LiteLLM-keyed catalog metadata."""
    max_input = max_input_tokens(facts)
    metadata: dict[str, Any] = {}
    if include_null_limits:
        metadata["max_input_tokens"] = max_input
        metadata["max_output_tokens"] = facts.output_limit
        metadata["max_tokens"] = facts.output_limit
    else:
        if max_input is not None and max_input > 0:
            metadata["max_input_tokens"] = max_input
        if facts.output_limit is not None and facts.output_limit > 0:
            metadata["max_output_tokens"] = facts.output_limit
            metadata["max_tokens"] = facts.output_limit
    if model_provider is not None:
        metadata["provider"] = model_provider
    metadata.update(
        {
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
    )
    if include_display_name and facts.name is not None:
        metadata["display_name"] = facts.name
    if release_date is not None:
        metadata["release_date"] = release_date
    if facts.reasoning_levels is not None:
        metadata["reasoning_levels"] = [level.value for level in facts.reasoning_levels]
    if facts.default_reasoning_level is not None:
        metadata["default_reasoning_level"] = facts.default_reasoning_level.value
    if base_model is not None:
        metadata["base_model"] = base_model
    if prices:
        metadata.update(prices)
    return metadata


def profile_to_catalog_metadata(
    profile: ResolvedModelProfile, *, include_price: bool = True
) -> dict[str, Any]:
    """Convert a resolved models.dev profile into LiteLLM-keyed catalog metadata."""
    return catalog_metadata_from_facts(
        profile.facts,
        base_model=profile.base_model,
        prices=profile.price if include_price else None,
    )


def non_empty_str(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def parse_reasoning_levels(raw: object) -> tuple[ReasoningLevel, ...] | None:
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
    row: Mapping[str, Any], *, fallback: ModelFacts | None = None
) -> ModelFacts:
    def pick(key: str, default: object) -> object:
        return row[key] if key in row else default

    return ModelFacts(
        name=_opt_str(pick("name", fallback.name if fallback else None)),
        type=str(pick("type", fallback.type if fallback else "chat")),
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
            parse_reasoning_levels(row["reasoning_levels"])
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
def load_base_models() -> Mapping[str, ModelFacts]:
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
    exact = load_provider_matching_models(provider_slug).get(candidate)
    if exact is not None:
        return exact
    return _provider_models_lower_index(provider_slug).get(candidate.lower())
