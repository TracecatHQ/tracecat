"""Decode provider-reported model facts once and resolve effective catalog row facts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, replace
from typing import Any

from tracecat.agent.catalog.cloud_matching import is_cloud_catalog_provider
from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.reasoning import read_reasoning_levels
from tracecat.agent.catalog.snapshot import (
    catalog_facts_from_model_facts,
    catalog_facts_to_metadata,
    resolve_base_model_profile,
    resolve_match_target_profile,
)
from tracecat.agent.catalog.types import (
    STANDARD_SERVER_FACT_KEYS,
    CatalogModelFacts,
    has_image_input_modality,
    positive_int,
)
from tracecat.agent.usage.pricing import extract_catalog_rates, is_priceable_rates

__all__ = [
    "STANDARD_SERVER_FACT_KEYS",
    "decode_discovered_model_metadata",
    "decode_litellm_facts",
    "decode_ollama_facts",
    "decode_openrouter_facts",
    "decode_vllm_facts",
    "extract_server_reported_facts",
    "is_custom_catalog_row",
    "merge_catalog_facts",
    "resolve_catalog_row_facts",
]

_OPENROUTER_RAW_KEYS = frozenset(
    {"context_length", "top_provider", "architecture", "reasoning"}
)


def decode_vllm_facts(payload: Mapping[str, Any]) -> CatalogModelFacts:
    """Decode vLLM ``/v1/models`` item fields into ``CatalogModelFacts``."""
    return CatalogModelFacts(
        max_input_tokens=positive_int(payload.get("max_model_len"))
    )


def decode_openrouter_facts(payload: Mapping[str, Any]) -> CatalogModelFacts:
    """Decode OpenRouter ``/api/v1/models`` item fields into ``CatalogModelFacts``."""
    max_input = positive_int(payload.get("context_length"))
    max_output: int | None = None
    supports_vision: bool | None = None
    supports_reasoning: bool | None = None
    reasoning_levels: tuple[ReasoningLevel, ...] | None = None

    top_provider = payload.get("top_provider")
    if isinstance(top_provider, Mapping):
        if max_input is None:
            max_input = positive_int(top_provider.get("context_length"))
        max_output = positive_int(top_provider.get("max_completion_tokens"))
    architecture = payload.get("architecture")
    if isinstance(architecture, Mapping):
        modalities = architecture.get("input_modalities")
        if isinstance(modalities, list):
            supports_vision = has_image_input_modality(modalities)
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
    updates: dict[str, Any] = {}
    if parsed.max_output_tokens is None:
        max_tokens = positive_int(model_info.get("max_tokens"))
        if max_tokens is not None:
            updates["max_output_tokens"] = max_tokens
    if parsed.supports_reasoning is False and parsed.reasoning_levels is None:
        updates["reasoning_levels"] = (ReasoningLevel.OFF,)
    return replace(parsed, **updates) if updates else parsed


def decode_ollama_facts(payload: Mapping[str, Any]) -> CatalogModelFacts:
    """Decode Ollama ``POST /api/show`` payload into ``CatalogModelFacts``."""
    max_input: int | None = None
    supports_reasoning: bool | None = None
    supports_vision: bool | None = None
    reasoning_levels: tuple[ReasoningLevel, ...] | None = None

    ollama_info = payload.get("model_info")
    if isinstance(ollama_info, Mapping):
        for key, value in ollama_info.items():
            if isinstance(key, str) and key.endswith(".context_length"):
                if parsed := positive_int(value):
                    max_input = parsed
                    break
    capabilities = payload.get("capabilities")
    if isinstance(capabilities, list):
        cap_set = {c.lower() for c in capabilities if isinstance(c, str)}
        supports_reasoning = "thinking" in cap_set
        supports_vision = "vision" in cap_set
        if not supports_reasoning:
            reasoning_levels = (ReasoningLevel.OFF,)
    return CatalogModelFacts(
        max_input_tokens=max_input,
        supports_reasoning=supports_reasoning,
        supports_vision=supports_vision,
        reasoning_levels=reasoning_levels,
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
    """Decode raw vLLM or OpenRouter ``/models`` keys when standard keys are absent."""
    facts = CatalogModelFacts()
    if "max_model_len" in metadata:
        facts = merge_catalog_facts(facts, decode_vllm_facts(metadata))
    if any(key in metadata for key in _OPENROUTER_RAW_KEYS):
        facts = merge_catalog_facts(facts, decode_openrouter_facts(metadata))
    return facts


def decode_discovered_model_metadata(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Decode a discovered model row's provider-specific fields into standard catalog keys."""
    if CatalogModelFacts.from_metadata(raw) != CatalogModelFacts():
        return dict(raw)
    decoded = catalog_facts_to_metadata(_sniff_raw_provider_facts(raw))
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


def is_custom_catalog_row(organization_id: object | None, model_provider: str) -> bool:
    """Whether a catalog row is org-scoped and manually matched (not platform or managed cloud)."""
    return organization_id is not None and not is_cloud_catalog_provider(model_provider)


def _base_model_facts(base_model: str) -> CatalogModelFacts | None:
    profile = resolve_base_model_profile(base_model)
    if profile is None:
        return None
    return catalog_facts_from_model_facts(profile.facts)


def resolve_catalog_row_facts(
    metadata: Mapping[str, Any] | None,
    *,
    organization_id: object | None,
    model_provider: str,
    matched_model_id: str | None = None,
) -> CatalogModelFacts:
    """Resolve effective model facts from catalog metadata and any confirmed match.

    For custom rows with a confirmed match (``matched_model_id`` set): facts and
    Claude target identity come from the matched bundled profile, with
    server-reported values winning for the two token limits only and pricing
    coming solely from the matched entry (or ``None`` if unpriceable or gone).
    Unmatched custom rows use server-reported facts without pricing.
    Platform and managed cloud rows price from validated ``model_metadata`` rates.
    """
    server_facts = extract_server_reported_facts(metadata)
    custom_row = is_custom_catalog_row(organization_id, model_provider)
    if custom_row and matched_model_id:
        profile = resolve_match_target_profile(matched_model_id)
        if profile is None:
            return server_facts
        price_rates = profile.price if is_priceable_rates(profile.price) else None
        matched_facts = catalog_facts_from_model_facts(
            profile.facts,
            price_rates=price_rates,
            target_model_name=profile.base_model,
        )
        merged = merge_catalog_facts(matched_facts, server_facts)
        return replace(
            merged,
            max_input_tokens=(
                server_facts.max_input_tokens
                if server_facts.max_input_tokens is not None
                else matched_facts.max_input_tokens
            ),
            max_output_tokens=(
                server_facts.max_output_tokens
                if server_facts.max_output_tokens is not None
                else matched_facts.max_output_tokens
            ),
            price_rates=matched_facts.price_rates,
        )
    facts = server_facts
    stored_base_model = (
        metadata["base_model"]
        if metadata and isinstance(metadata.get("base_model"), str)
        else None
    )
    if stored_base_model and (fallback := _base_model_facts(stored_base_model)):
        facts = merge_catalog_facts(facts, fallback)
    if (
        not custom_row
        and (rates := extract_catalog_rates(metadata))
        and is_priceable_rates(rates)
    ):
        facts = replace(facts, price_rates=rates)
    return facts
