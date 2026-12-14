"""Decode provider-reported model facts once and resolve effective catalog row facts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, replace
from typing import Any

from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.reasoning import read_reasoning_levels
from tracecat.agent.catalog.snapshot import (
    catalog_facts_from_model_facts,
    catalog_facts_to_metadata,
    resolve_base_model_profile,
)
from tracecat.agent.catalog.types import CatalogModelFacts

# Standard LiteLLM-keyed fact columns written at discovery and preserved when enrichment fails.
STANDARD_SERVER_FACT_KEYS: tuple[str, ...] = (
    "max_input_tokens",
    "max_output_tokens",
    "supports_reasoning",
    "supports_vision",
    "reasoning_levels",
    "default_reasoning_level",
)
_OPENROUTER_RAW_KEYS = frozenset(
    {"context_length", "top_provider", "architecture", "reasoning"}
)


def _positive_int(value: object) -> int | None:
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool) and value > 0
        else None
    )


def decode_vllm_facts(payload: Mapping[str, Any]) -> CatalogModelFacts:
    """Decode vLLM ``/v1/models`` item fields into ``CatalogModelFacts``."""
    return CatalogModelFacts(
        max_input_tokens=_positive_int(payload.get("max_model_len"))
    )


def decode_openrouter_facts(payload: Mapping[str, Any]) -> CatalogModelFacts:
    """Decode OpenRouter ``/api/v1/models`` item fields into ``CatalogModelFacts``."""
    max_input = _positive_int(payload.get("context_length"))
    max_output: int | None = None
    supports_vision: bool | None = None
    supports_reasoning: bool | None = None
    reasoning_levels: tuple[ReasoningLevel, ...] | None = None

    top_provider = payload.get("top_provider")
    if isinstance(top_provider, Mapping):
        if max_input is None:
            max_input = _positive_int(top_provider.get("context_length"))
        max_output = _positive_int(top_provider.get("max_completion_tokens"))
    architecture = payload.get("architecture")
    if isinstance(architecture, Mapping):
        modalities = architecture.get("input_modalities")
        if isinstance(modalities, list):
            supports_vision = any(
                isinstance(m, str) and (m == "image" or m.startswith("image/"))
                for m in modalities
            )
    reasoning_block = payload.get("reasoning")
    if isinstance(reasoning_block, Mapping):
        efforts = read_reasoning_levels(
            {"reasoning_levels": reasoning_block.get("supported_efforts")}
        )
        if efforts is not None:
            reasoning_levels = efforts
            supports_reasoning = any(lvl != ReasoningLevel.OFF for lvl in efforts)
    return CatalogModelFacts(
        max_input_tokens=max_input,
        max_output_tokens=max_output,
        supports_reasoning=supports_reasoning,
        supports_vision=supports_vision,
        reasoning_levels=reasoning_levels,
    )


def decode_litellm_facts(model_info: Mapping[str, Any]) -> CatalogModelFacts:
    """Decode LiteLLM ``/model/info`` ``model_info`` mapping into ``CatalogModelFacts``."""
    parsed = CatalogModelFacts.from_metadata(model_info)
    if parsed.max_output_tokens is None:
        max_tokens = _positive_int(model_info.get("max_tokens"))
        if max_tokens is not None:
            return replace(parsed, max_output_tokens=max_tokens)
    return parsed


def decode_ollama_facts(payload: Mapping[str, Any]) -> CatalogModelFacts:
    """Decode Ollama ``POST /api/show`` payload into ``CatalogModelFacts``."""
    max_input: int | None = None
    supports_reasoning: bool | None = None
    supports_vision: bool | None = None

    ollama_info = payload.get("model_info")
    if isinstance(ollama_info, Mapping):
        for key, value in ollama_info.items():
            if isinstance(key, str) and key.endswith(".context_length"):
                if parsed := _positive_int(value):
                    max_input = parsed
                    break
    capabilities = payload.get("capabilities")
    if isinstance(capabilities, list):
        cap_set = {c.lower() for c in capabilities if isinstance(c, str)}
        supports_reasoning = "thinking" in cap_set
        supports_vision = "vision" in cap_set
    return CatalogModelFacts(
        max_input_tokens=max_input,
        supports_reasoning=supports_reasoning,
        supports_vision=supports_vision,
    )


def merge_catalog_facts(
    primary: CatalogModelFacts, fallback: CatalogModelFacts
) -> CatalogModelFacts:
    """Fill ``None`` fields on ``primary`` from ``fallback``."""
    primary_map = asdict(primary)
    updates = {
        key: value
        for key, value in asdict(fallback).items()
        if primary_map[key] is None and value is not None
    }
    return replace(primary, **updates) if updates else primary


def _sniff_raw_provider_facts(metadata: Mapping[str, Any]) -> CatalogModelFacts:
    """Decode raw provider-specific keys from ``metadata`` when standard keys are absent."""
    facts = CatalogModelFacts()
    if "max_model_len" in metadata:
        facts = merge_catalog_facts(facts, decode_vllm_facts(metadata))
    if any(key in metadata for key in _OPENROUTER_RAW_KEYS):
        facts = merge_catalog_facts(facts, decode_openrouter_facts(metadata))
    model_info = metadata.get("model_info")
    if isinstance(model_info, Mapping):
        facts = merge_catalog_facts(facts, decode_litellm_facts(model_info))
    ollama_show = metadata.get("ollama_show")
    if isinstance(ollama_show, Mapping):
        facts = merge_catalog_facts(facts, decode_ollama_facts(ollama_show))
    return facts


def decode_discovered_model_metadata(
    provider: str, raw: Mapping[str, Any]
) -> dict[str, Any]:
    """Decode a discovered model row's provider-specific fields into standard catalog keys."""
    if CatalogModelFacts.from_metadata(raw) != CatalogModelFacts():
        return dict(raw)
    if provider == "vllm":
        facts = decode_vllm_facts(raw)
    elif provider == "openrouter":
        facts = decode_openrouter_facts(raw)
    else:
        facts = _sniff_raw_provider_facts(raw)
    decoded = catalog_facts_to_metadata(facts)
    # Decoded standard keys win over raw fields if keys collide.
    return {**raw, **decoded} if decoded else dict(raw)


def extract_server_reported_facts(
    metadata: Mapping[str, Any] | None,
) -> CatalogModelFacts:
    """Read server-reported facts from standard catalog keys, falling back only for unmigrated rows."""
    if not metadata:
        return CatalogModelFacts()
    standard = CatalogModelFacts.from_metadata(metadata)
    if standard != CatalogModelFacts():
        return standard
    return _sniff_raw_provider_facts(metadata)


def _base_model_facts(base_model: str) -> CatalogModelFacts | None:
    profile = resolve_base_model_profile(base_model)
    if profile is None:
        return None
    return catalog_facts_from_model_facts(profile.facts)


def resolve_catalog_row_facts(
    metadata: Mapping[str, Any] | None,
    *,
    matched_base_model: str | None = None,
) -> CatalogModelFacts:
    """Resolve effective model facts from catalog metadata and any linked base model.

    For matched custom-provider rows (``matched_base_model`` set): server-reported
    values win for limits (``max_input_tokens``, ``max_output_tokens``) while the
    matched base model wins for reasoning levels and capability flags (falling back
    to server-reported values only when the base model omits them).

    For enriched cloud rows (``metadata["base_model"]`` set without an explicit
    custom match): stored provider-specific cloud facts win on every field, and the
    canonical base model fills only missing fields.
    """
    stored_facts = extract_server_reported_facts(metadata)
    if matched_base_model:
        base_facts = _base_model_facts(matched_base_model)
        if base_facts is None:
            return stored_facts
        limits_from_server = replace(
            base_facts,
            max_input_tokens=(
                stored_facts.max_input_tokens
                if stored_facts.max_input_tokens is not None
                else base_facts.max_input_tokens
            ),
            max_output_tokens=(
                stored_facts.max_output_tokens
                if stored_facts.max_output_tokens is not None
                else base_facts.max_output_tokens
            ),
        )
        return merge_catalog_facts(limits_from_server, stored_facts)
    stored_base_model = (
        metadata["base_model"]
        if metadata and isinstance(metadata.get("base_model"), str)
        else None
    )
    if stored_base_model and (fallback := _base_model_facts(stored_base_model)):
        return merge_catalog_facts(stored_facts, fallback)
    return stored_facts
