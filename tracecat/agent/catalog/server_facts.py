"""Decode provider-reported model facts once and resolve effective catalog row facts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from typing import Any, Literal

from tracecat.agent.catalog.cloud_matching import (
    is_cloud_catalog_provider,
    resolve_cloud_model_profile,
)
from tracecat.agent.catalog.custom_matching import resolve_auto_model_match
from tracecat.agent.catalog.enums import CatalogMatchSource, ReasoningLevel
from tracecat.agent.catalog.reasoning import read_reasoning_levels
from tracecat.agent.catalog.snapshot import (
    MATCHABLE_MODEL_TYPES,
    ResolvedModelProfile,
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
from tracecat.logger import logger

type MatchSource = Literal["user", "auto", "none"]
type MatchTier = Literal[
    "user_override",
    "cloud_exact",
    "origin_lab",
    "reference_host",
    "unmatched",
]


@dataclass(frozen=True, slots=True)
class CatalogModelMatchResolution:
    """Resolved bundled match and provenance for an org-scoped catalog row."""

    profile: ResolvedModelProfile | None
    source: MatchSource
    tier: MatchTier
    override_unavailable: bool = False
    cleared_by_user: bool = False


__all__ = [
    "STANDARD_SERVER_FACT_KEYS",
    "CatalogModelMatchResolution",
    "MatchSource",
    "MatchTier",
    "compute_auto_model_match",
    "compute_stored_auto_match",
    "decode_discovered_model_metadata",
    "decode_litellm_facts",
    "decode_ollama_facts",
    "decode_openrouter_facts",
    "decode_vllm_facts",
    "extract_server_reported_facts",
    "is_custom_catalog_row",
    "merge_catalog_facts",
    "resolve_catalog_model_match",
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


def compute_auto_model_match(
    metadata: Mapping[str, Any] | None,
    *,
    model_provider: str,
    model_name: str = "",
) -> CatalogModelMatchResolution:
    """Compute the best-effort automatic match for an org-scoped catalog row (write/sync time).

    Resolution order:
    2. Cloud rows: exact bundled cloud provider entry (Bedrock, Vertex, Azure).
    3. Origin lab: derive canonical base model from the name and pick the lab's own entry.
    4. Reference hosts (OpenRouter, Bedrock, Vertex, Azure) for that base model.
    5. Otherwise unmatched (no price, server-reported facts only).
    Never auto-picks an arbitrary Tier 3 reseller.
    """
    if is_cloud_catalog_provider(model_provider):
        cloud_profile = resolve_cloud_model_profile(
            model_provider, metadata or {}, model_name=model_name or None
        )
        if cloud_profile is not None:
            return CatalogModelMatchResolution(
                profile=cloud_profile,
                source="auto",
                tier="cloud_exact",
            )

    if auto := resolve_auto_model_match(model_provider, model_name, metadata):
        profile, auto_tier = auto
        return CatalogModelMatchResolution(
            profile=profile,
            source="auto",
            tier=auto_tier,
        )

    return CatalogModelMatchResolution(
        profile=None,
        source="none",
        tier="unmatched",
    )


def compute_stored_auto_match(
    model_provider: str,
    model_name: str,
    metadata: Mapping[str, Any] | None,
) -> tuple[str | None, str | None]:
    """Return ``(matched_model_id, match_source)`` to store on insert/refresh/sync."""
    resolution = compute_auto_model_match(
        metadata,
        model_provider=model_provider,
        model_name=model_name,
    )
    if resolution.profile is None:
        return None, None
    return resolution.profile.stored_override_key, CatalogMatchSource.AUTO.value


def resolve_catalog_model_match(
    *,
    organization_id: object | None,
    model_provider: str,
    model_name: str = "",
    matched_model_id: str | None = None,
    match_source: str | None = None,
) -> CatalogModelMatchResolution:
    """Resolve an org-scoped catalog row's stored match state without read-time auto-matching.

    Stored ``(matched_model_id, match_source)`` states:
    - ``(id, 'user')``: explicit user override; if target disappeared from the
      bundled snapshot, log a warning, price nothing, and flag ``override_unavailable=True``.
    - ``(NULL, 'user')``: user explicitly chose no price (``cleared_by_user=True``).
    - ``(id, 'auto')``: stored automatic match; repaired on startup/refresh sync if stale.
    - ``(NULL, NULL)`` / platform rows: unmatched (no price, server-reported facts only).
    """
    if organization_id is None:
        return CatalogModelMatchResolution(
            profile=None, source="none", tier="unmatched"
        )
    if matched_model_id is None:
        if match_source == CatalogMatchSource.USER:
            return CatalogModelMatchResolution(
                profile=None,
                source="user",
                tier="unmatched",
                cleared_by_user=True,
            )
        return CatalogModelMatchResolution(
            profile=None, source="none", tier="unmatched"
        )

    profile = resolve_match_target_profile(matched_model_id)
    if match_source == CatalogMatchSource.USER:
        if profile is not None and profile.facts.type in MATCHABLE_MODEL_TYPES:
            return CatalogModelMatchResolution(
                profile=profile,
                source="user",
                tier="user_override",
            )
        logger.warning(
            "Stored catalog model match override is no longer in bundled catalog; "
            "leaving row unpriced",
            model_provider=model_provider,
            model_name=model_name,
            matched_model_id=matched_model_id,
        )
        return CatalogModelMatchResolution(
            profile=None,
            source="user",
            tier="unmatched",
            override_unavailable=True,
        )

    if profile is not None and profile.facts.type in MATCHABLE_MODEL_TYPES:
        return CatalogModelMatchResolution(
            profile=profile,
            source="auto",
            tier=(
                "cloud_exact"
                if is_cloud_catalog_provider(model_provider)
                else "origin_lab"
            ),
        )
    logger.warning(
        "Stored automatic catalog model match is no longer in bundled catalog; "
        "will be rematched on next sync",
        model_provider=model_provider,
        model_name=model_name,
        matched_model_id=matched_model_id,
    )
    return CatalogModelMatchResolution(
        profile=None,
        source="none",
        tier="unmatched",
    )


def _effective_price_rates(
    profile: ResolvedModelProfile,
) -> dict[str, float] | None:
    """Return validated per-token rates for ``profile`` (embedding input-only allowed)."""
    if not profile.price or not is_priceable_rates(
        profile.price, model_type=profile.facts.type
    ):
        return None
    rates = dict(profile.price)
    if profile.facts.type == "embedding" and "output_cost_per_token" not in rates:
        rates["output_cost_per_token"] = 0.0
    return rates


def resolve_catalog_row_facts(
    metadata: Mapping[str, Any] | None,
    *,
    organization_id: object | None,
    model_provider: str,
    model_name: str = "",
    matched_model_id: str | None = None,
    match_source: str | None = None,
    resolution: CatalogModelMatchResolution | None = None,
) -> CatalogModelFacts:
    """Resolve effective model facts and live snapshot pricing from a row's stored match.

    - Org-scoped rows (both custom and cloud): look up the stored match key live
      against the bundled snapshot. Custom rows keep server-reported token limits
      when present; cloud rows resolve prices and facts live from the snapshot.
    - Platform rows (``organization_id is None``): read directly from validated
      platform ``model_metadata``.
    """
    if organization_id is not None:
        resolved = (
            resolution
            if resolution is not None
            else resolve_catalog_model_match(
                organization_id=organization_id,
                model_provider=model_provider,
                model_name=model_name,
                matched_model_id=matched_model_id,
                match_source=match_source,
            )
        )
        if resolved.profile is None:
            return extract_server_reported_facts(metadata)
        custom_row = is_custom_catalog_row(organization_id, model_provider)
        server_facts = (
            extract_server_reported_facts(metadata)
            if custom_row
            else CatalogModelFacts()
        )
        matched_facts = catalog_facts_from_model_facts(
            resolved.profile.facts,
            price_rates=_effective_price_rates(resolved.profile),
            target_model_name=resolved.profile.base_model,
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

    facts = extract_server_reported_facts(metadata)
    stored_base_model = (
        metadata["base_model"]
        if metadata and isinstance(metadata.get("base_model"), str)
        else None
    )
    if stored_base_model and (fallback := _base_model_facts(stored_base_model)):
        facts = merge_catalog_facts(facts, fallback)
    if (rates := extract_catalog_rates(metadata)) and is_priceable_rates(rates):
        facts = replace(facts, price_rates=rates)
    return facts
