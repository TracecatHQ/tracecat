"""Resolve cloud-provider catalog rows (Bedrock, Vertex AI, Azure) against bundled profiles."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from tracecat.agent.bedrock import resolve_foundation_model_id
from tracecat.agent.catalog.snapshot import (
    ResolvedModelProfile,
    base_models_by_suffix,
    catalog_metadata_from_facts,
    lookup_provider_profile,
    non_empty_str,
)
from tracecat.agent.catalog.types import (
    AZURE_MODEL_ID_METADATA_KEY,
    BEDROCK_FOUNDATION_MODEL_METADATA_KEY,
    STANDARD_SERVER_FACT_KEYS,
    TOKEN_RATE_METADATA_KEYS,
)

# Metadata keys populated from a resolved models.dev profile (stripped on retarget).
_DERIVED_FACT_KEYS = frozenset(STANDARD_SERVER_FACT_KEYS) | frozenset(
    {
        "base_model",
        "max_tokens",
        "supports_function_calling",
        "supports_pdf_input",
        "supports_response_schema",
        "supports_tool_choice",
    }
)
# Cross-region Bedrock inference profile prefixes (e.g. ``us.``, ``us-gov.``, ``eu.``, ``global.``).
_BEDROCK_REGION_PREFIX_RE = re.compile(r"^(?:us-gov|us|eu|apac|global|jp|au|ca)\.")
_BEDROCK_ARN_PROFILE_SUFFIX_RE = re.compile(
    r"^arn:[^:]+:bedrock:[^:]*:[^:]*:(?:inference-profile|foundation-model)/(.+)$"
)
# Vertex publisher prefix (e.g. ``publishers/anthropic/models/claude-opus-4-6``).
_VERTEX_PUBLISHER_PREFIX_RE = re.compile(r"^publishers/[^/]+/models/")
# Version suffix with dash vs Vertex ``@`` (e.g. ``-20251001`` <-> ``@20251001``).
_DATE_SUFFIX_DASH_RE = re.compile(r"-(\d{8})$")
_DATE_SUFFIX_AT_RE = re.compile(r"@(\d{8})$")
_CLOUD_CATALOG_PROVIDERS = frozenset(
    {"bedrock", "vertex_ai", "azure_ai", "azure_openai"}
)


def is_cloud_catalog_provider(model_provider: str) -> bool:
    """Whether ``model_provider`` is one of the managed cloud catalog providers."""
    return model_provider in _CLOUD_CATALOG_PROVIDERS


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


def _resolve_bedrock_profile(
    metadata: Mapping[str, Any],
    *,
    model_name: str | None = None,
) -> ResolvedModelProfile | None:
    """Resolve a Bedrock row: regional profile first (for regional pricing), else foundation ID."""
    candidates: list[str] = []
    for raw in (
        metadata.get("inference_profile_id"),
        resolve_foundation_model_id(metadata),
        metadata.get("model_id"),
    ):
        if value := non_empty_str(raw):
            candidates.append(value)
    if not candidates and (value := non_empty_str(model_name)):
        candidates.append(value)
    expanded: list[str] = []
    for candidate in candidates:
        if arn_match := _BEDROCK_ARN_PROFILE_SUFFIX_RE.match(candidate):
            candidate = arn_match.group(1)
        expanded.append(candidate)
        stripped = _BEDROCK_REGION_PREFIX_RE.sub("", candidate)
        if stripped != candidate:
            expanded.append(stripped)
    for candidate in dict.fromkeys(expanded):
        if match := lookup_provider_profile("amazon-bedrock", candidate):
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
    *,
    model_name: str | None = None,
) -> ResolvedModelProfile | None:
    vertex_model = non_empty_str(metadata.get("vertex_model")) or non_empty_str(
        model_name
    )
    if vertex_model is None:
        return None
    candidates = _vertex_candidates(vertex_model)
    for slug in ("google-vertex", "google-vertex-anthropic"):
        for candidate in candidates:
            if match := lookup_provider_profile(slug, candidate):
                return match
    # Unlisted Vertex model: fall back to base_models.json for limits/levels (no price).
    base_by_suffix = base_models_by_suffix()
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
        if ref := non_empty_str(metadata.get("azure_ai_model_name")) or non_empty_str(
            model_name
        ):
            candidates.append(ref)
    elif model_provider == "azure_openai":
        for raw in (
            metadata.get(AZURE_MODEL_ID_METADATA_KEY),
            metadata.get("deployment_name"),
        ):
            if ref := non_empty_str(raw):
                candidates.append(ref)
        if not candidates and (ref := non_empty_str(model_name)):
            candidates.append(ref)
    for candidate in dict.fromkeys(candidates):
        if match := lookup_provider_profile("azure", candidate):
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
            return _resolve_bedrock_profile(metadata, model_name=model_name)
        case "vertex_ai":
            return _resolve_vertex_profile(metadata, model_name=model_name)
        case "azure_ai" | "azure_openai":
            return _resolve_azure_profile(
                model_provider, metadata, model_name=model_name
            )
        case _:
            return None


def is_derived_catalog_fact_key(key: str) -> bool:
    """Whether ``key`` is a platform-derived model fact or pricing key."""
    return key in _DERIVED_FACT_KEYS or key.startswith(TOKEN_RATE_METADATA_KEYS)


def strip_derived_catalog_facts(metadata: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of ``metadata`` without derived facts or token rate keys."""
    return {
        key: value
        for key, value in metadata.items()
        if not is_derived_catalog_fact_key(key)
    }


def enrich_cloud_catalog_metadata(
    model_provider: str,
    metadata: Mapping[str, Any],
    *,
    model_name: str | None = None,
) -> dict[str, Any]:
    """Replace stale derived facts with the matched cloud profile; no-op for other providers."""
    if not is_cloud_catalog_provider(model_provider):
        return dict(metadata)
    cleaned = strip_derived_catalog_facts(metadata)
    profile = resolve_cloud_model_profile(
        model_provider, cleaned, model_name=model_name
    )
    if profile is None:
        return cleaned
    return {
        **cleaned,
        **catalog_metadata_from_facts(
            profile.facts, base_model=profile.base_model, prices=profile.price
        ),
    }
