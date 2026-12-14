"""Read server-reported facts from standard catalog keys and resolve effective row facts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, replace
from typing import Any

from tracecat.agent.catalog.snapshot import (
    catalog_metadata_from_facts,
    resolve_base_model_profile,
)
from tracecat.agent.catalog.types import CatalogModelFacts
from tracecat.agent.provider.discovery import (
    decode_litellm_facts,
    decode_ollama_facts,
    decode_openrouter_facts,
    decode_vllm_facts,
)

# Standard LiteLLM-keyed fact columns written at discovery and preserved across failed refreshes.
STANDARD_SERVER_FACT_KEYS: tuple[str, ...] = (
    "max_input_tokens",
    "max_output_tokens",
    "supports_reasoning",
    "supports_vision",
    "reasoning_levels",
    "default_reasoning_level",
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


def _legacy_raw_provider_facts(metadata: Mapping[str, Any]) -> CatalogModelFacts:
    """Read fallback for pre-normalization rows that have no standard fact keys yet.

    Remove in a follow-up once existing custom-provider rows have refreshed.
    """
    facts = CatalogModelFacts()
    if "max_model_len" in metadata:
        facts = merge_catalog_facts(facts, decode_vllm_facts(metadata))
    if any(
        k in metadata
        for k in ("context_length", "top_provider", "architecture", "reasoning")
    ):
        facts = merge_catalog_facts(facts, decode_openrouter_facts(metadata))
    model_info = metadata.get("model_info")
    if isinstance(model_info, Mapping):
        facts = merge_catalog_facts(facts, decode_litellm_facts(model_info))
    ollama_show = metadata.get("ollama_show")
    if isinstance(ollama_show, Mapping):
        facts = merge_catalog_facts(facts, decode_ollama_facts(ollama_show))
    return facts


def extract_server_reported_facts(
    metadata: Mapping[str, Any] | None,
) -> CatalogModelFacts:
    """Read server-reported facts from standard catalog keys, falling back only for unmigrated rows."""
    if not metadata:
        return CatalogModelFacts()
    standard = CatalogModelFacts.from_metadata(metadata)
    if standard != CatalogModelFacts():
        return standard
    return _legacy_raw_provider_facts(metadata)


def _base_model_facts(base_model: str) -> CatalogModelFacts | None:
    profile = resolve_base_model_profile(base_model)
    if profile is None:
        return None
    return CatalogModelFacts.from_metadata(
        catalog_metadata_from_facts(profile.facts, base_model=profile.base_model)
    )


def resolve_catalog_row_facts(
    metadata: Mapping[str, Any] | None,
    *,
    matched_base_model: str | None = None,
) -> CatalogModelFacts:
    """Resolve effective model facts: server-reported / stored facts -> base model -> None.

    Server-reported limits (and enriched cloud-provider limits) take precedence over
    the canonical models.dev base model; the base model fills only unreported fields.
    """
    stored_facts = extract_server_reported_facts(metadata)
    base_model = matched_base_model
    if not base_model and metadata and isinstance(metadata.get("base_model"), str):
        base_model = metadata["base_model"] or None
    if not base_model:
        return stored_facts
    fallback = _base_model_facts(base_model)
    if fallback is None:
        return stored_facts
    return merge_catalog_facts(stored_facts, fallback)
