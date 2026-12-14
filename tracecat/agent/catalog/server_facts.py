"""Decode server-reported provider facts at discovery and resolve effective catalog row facts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import fields, replace
from typing import Any

from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.snapshot import (
    parse_reasoning_levels,
    profile_to_catalog_metadata,
    resolve_base_model_profile,
)
from tracecat.agent.catalog.types import CatalogModelFacts


def _positive_int(value: object) -> int | None:
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool) and value > 0
        else None
    )


def merge_catalog_facts(
    primary: CatalogModelFacts, fallback: CatalogModelFacts
) -> CatalogModelFacts:
    """Fill ``None`` fields on ``primary`` from ``fallback``."""
    updates: dict[str, Any] = {}
    for f in fields(CatalogModelFacts):
        # Dynamic dataclass field merge avoids field-by-field rebuilds.
        primary_val = getattr(primary, f.name)
        # Dynamic dataclass field lookup on the same CatalogModelFacts field.
        fallback_val = getattr(fallback, f.name)
        if primary_val is None and fallback_val is not None:
            updates[f.name] = fallback_val
    return replace(primary, **updates) if updates else primary


def _legacy_raw_provider_facts(metadata: Mapping[str, Any]) -> CatalogModelFacts:
    """Fallback decoder for pre-normalization rows not yet refreshed at discovery.

    Remove in a follow-up once existing custom-provider rows have refreshed.
    """
    max_input: int | None = _positive_int(metadata.get("max_model_len"))
    max_output: int | None = None
    supports_reasoning: bool | None = None
    supports_vision: bool | None = None
    reasoning_levels: tuple[ReasoningLevel, ...] | None = None
    default_reasoning_level: ReasoningLevel | None = None

    # OpenRouter /api/v1/models fields.
    if max_input is None:
        max_input = _positive_int(metadata.get("context_length"))
    top_provider = metadata.get("top_provider")
    if isinstance(top_provider, Mapping):
        if max_input is None:
            max_input = _positive_int(top_provider.get("context_length"))
        max_output = _positive_int(top_provider.get("max_completion_tokens"))
    architecture = metadata.get("architecture")
    if isinstance(architecture, Mapping):
        modalities = architecture.get("input_modalities")
        if isinstance(modalities, list):
            supports_vision = any(
                isinstance(m, str) and (m == "image" or m.startswith("image/"))
                for m in modalities
            )
    reasoning_block = metadata.get("reasoning")
    if isinstance(reasoning_block, Mapping):
        efforts = parse_reasoning_levels(reasoning_block.get("supported_efforts"))
        if efforts is not None:
            reasoning_levels = efforts
            supports_reasoning = any(lvl != ReasoningLevel.OFF for lvl in efforts)

    # LiteLLM /model/info nested dict.
    model_info = metadata.get("model_info")
    if isinstance(model_info, Mapping):
        nested = CatalogModelFacts.from_metadata(model_info)
        if max_input is None:
            max_input = nested.max_input_tokens
        if max_output is None:
            max_output = (
                nested.max_output_tokens
                if nested.max_output_tokens is not None
                else _positive_int(model_info.get("max_tokens"))
            )
        if supports_reasoning is None:
            supports_reasoning = nested.supports_reasoning
        if supports_vision is None:
            supports_vision = nested.supports_vision
        if reasoning_levels is None:
            reasoning_levels = nested.reasoning_levels
        if default_reasoning_level is None:
            default_reasoning_level = nested.default_reasoning_level

    # Ollama /api/show nested dict.
    ollama_show = metadata.get("ollama_show")
    if isinstance(ollama_show, Mapping):
        ollama_info = ollama_show.get("model_info")
        if max_input is None and isinstance(ollama_info, Mapping):
            for key, value in ollama_info.items():
                if isinstance(key, str) and key.endswith(".context_length"):
                    if parsed := _positive_int(value):
                        max_input = parsed
                        break
        capabilities = ollama_show.get("capabilities")
        if isinstance(capabilities, list):
            cap_set = {c.lower() for c in capabilities if isinstance(c, str)}
            if supports_reasoning is None and "thinking" in cap_set:
                supports_reasoning = True
            if supports_vision is None and "vision" in cap_set:
                supports_vision = True

    return CatalogModelFacts(
        max_input_tokens=max_input,
        max_output_tokens=max_output,
        supports_reasoning=supports_reasoning,
        supports_vision=supports_vision,
        reasoning_levels=reasoning_levels,
        default_reasoning_level=default_reasoning_level,
    )


def catalog_facts_to_metadata(facts: CatalogModelFacts) -> dict[str, Any]:
    """Serialize non-null ``CatalogModelFacts`` fields under standard catalog metadata keys."""
    out: dict[str, Any] = {}
    if facts.max_input_tokens is not None:
        out["max_input_tokens"] = facts.max_input_tokens
    if facts.max_output_tokens is not None:
        out["max_output_tokens"] = facts.max_output_tokens
    if facts.supports_reasoning is not None:
        out["supports_reasoning"] = facts.supports_reasoning
    if facts.supports_vision is not None:
        out["supports_vision"] = facts.supports_vision
    if facts.reasoning_levels is not None:
        out["reasoning_levels"] = [level.value for level in facts.reasoning_levels]
    if facts.default_reasoning_level is not None:
        out["default_reasoning_level"] = facts.default_reasoning_level.value
    return out


def normalize_discovered_model_metadata(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Decode provider-specific discovery fields into standard catalog keys once at discovery."""
    normalized = dict(raw)
    facts = extract_server_reported_facts(raw)
    for key, value in catalog_facts_to_metadata(facts).items():
        normalized.setdefault(key, value)
    return normalized


def extract_server_reported_facts(
    metadata: Mapping[str, Any] | None,
) -> CatalogModelFacts:
    """Read server-reported facts from standard catalog keys, with legacy raw-payload fallback."""
    if not metadata:
        return CatalogModelFacts()
    standard = CatalogModelFacts.from_metadata(metadata)
    # Fast path: skip raw provider payload parsing when no legacy shapes are present.
    if not any(
        key in metadata
        for key in (
            "max_model_len",
            "context_length",
            "top_provider",
            "architecture",
            "reasoning",
            "model_info",
            "ollama_show",
        )
    ):
        return standard
    return merge_catalog_facts(standard, _legacy_raw_provider_facts(metadata))


def resolve_catalog_row_facts(
    metadata: Mapping[str, Any] | None,
    *,
    matched_base_model: str | None = None,
) -> CatalogModelFacts:
    """Resolve effective model facts: linked models.dev profile -> server-reported -> None."""
    server_facts = extract_server_reported_facts(metadata)
    if not matched_base_model:
        return server_facts
    profile = resolve_base_model_profile(matched_base_model)
    if profile is None:
        return server_facts
    linked = CatalogModelFacts.from_metadata(
        profile_to_catalog_metadata(profile, include_price=False)
    )
    return merge_catalog_facts(linked, server_facts)
