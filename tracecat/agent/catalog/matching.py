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
from tracecat.agent.catalog.types import CatalogModelFacts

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


# ---------------------------------------------------------------------------
# Custom-provider matching & server-reported fact extraction (ENG-2801)
# ---------------------------------------------------------------------------

_AUTO_SUGGEST_MIN_SCORE = 0.85
_CANDIDATE_MIN_SCORE = 0.45
_SIZE_TOKEN_RE = re.compile(r"^\d+(?:\.\d+)?[bm]$")
_OLLAMA_QUANT_RE = re.compile(
    r"^(?:q\d[_a-z0-9]*|fp16|fp8|bf16|f16|f32|int\d+|awq|gptq|gguf|latest|text|cloud)$"
)
_FAMILY_VERSION_JOIN_RE = re.compile(r"([a-z])(\d+(?:\.\d+)?)")
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9.]+")
_NOISE_TOKENS = frozenset(
    {"instruct", "chat", "it", "hf", "gguf", "fp8", "fp16", "bf16"}
)


@dataclass(frozen=True, slots=True)
class ModelMatchCandidate:
    """One ranked models.dev base-model suggestion for a custom-provider row."""

    base_model: str
    name: str | None
    score: float


def _normalize_slug(raw: str) -> str:
    """Normalize a model identifier into comparable lowercase dash-separated form."""
    text = raw.strip().lower()
    # Handle Ollama name:tag (keep parameter size tags like 32b/70b, drop quant/latest tags).
    if ":" in text:
        base, _, tag = text.partition(":")
        tag_parts = [
            p for p in re.split(r"[-_]", tag) if p and not _OLLAMA_QUANT_RE.match(p)
        ]
        text = f"{base}-{'-'.join(tag_parts)}" if tag_parts else base
    # Drop leading HuggingFace / provider org prefix for suffix comparison.
    if "/" in text:
        text = text.rsplit("/", 1)[1]
    # Normalize dotted minor versions on Anthropic-style slugs (claude-sonnet-4.6 -> claude-sonnet-4-6)
    # while keeping llama-3.3 / qwen-2.5 tokens split cleanly during tokenization.
    text = text.replace("_", "-")
    return text


def _tokenize_model_name(raw: str) -> tuple[frozenset[str], frozenset[str]]:
    """Return (all_tokens, size_tokens) for fuzzy matching."""
    normalized = _normalize_slug(raw)
    # Split joined family+version like "llama3.3" -> "llama 3.3", "qwen3" -> "qwen 3".
    expanded = _FAMILY_VERSION_JOIN_RE.sub(r"\1-\2", normalized)
    raw_tokens = [tok for tok in _TOKEN_SPLIT_RE.split(expanded) if tok]
    tokens: set[str] = set()
    sizes: set[str] = set()
    for tok in raw_tokens:
        if _SIZE_TOKEN_RE.match(tok):
            sizes.add(tok)
            tokens.add(tok)
        elif "." in tok:
            # Keep both dotted ("3.3") and split ("3", "3") so "4.6" matches "4-6".
            tokens.add(tok)
            parts = [p for p in tok.split(".") if p]
            tokens.update(parts)
        else:
            tokens.add(tok)
    return frozenset(tokens), frozenset(sizes)


@functools.cache
def _normalized_base_model_index() -> tuple[
    Mapping[str, str],
    tuple[tuple[str, str | None, frozenset[str], frozenset[str], bool], ...],
]:
    """Precompute exact normalized lookups and tokenized entries for ``base_models.json``."""
    exact_map: dict[str, str] = {}
    entries: list[tuple[str, str | None, frozenset[str], frozenset[str], bool]] = []
    for base_id, facts in load_base_models().items():
        if facts.model_type != "chat":
            continue
        suffix = base_id.partition("/")[2].lower()
        exact_map.setdefault(base_id.lower(), base_id)
        exact_map.setdefault(suffix, base_id)
        dashed = suffix.replace(".", "-")
        exact_map.setdefault(dashed, base_id)
        # Also index without trailing -instruct for Ollama/vLLM short tags (e.g. llama-3.3-70b).
        for trim in ("-instruct", "-it"):
            if suffix.endswith(trim):
                trimmed = suffix[: -len(trim)]
                exact_map.setdefault(trimmed, base_id)
                exact_map.setdefault(trimmed.replace(".", "-"), base_id)
        tokens, sizes = _tokenize_model_name(base_id)
        is_instruct = "instruct" in tokens or "it" in tokens
        entries.append((base_id, facts.name, tokens, sizes, is_instruct))
    return exact_map, tuple(entries)


def _match_openrouter_slug(raw: str) -> str | None:
    """Resolve an OpenRouter model slug to its canonical ``base_model``."""
    candidates = [raw.strip()]
    if ":" in raw:
        # OpenRouter modifiers like ``:free`` or ``:thinking``.
        candidates.append(raw.strip().partition(":")[0])
    for candidate in candidates:
        if match := _lookup_provider("openrouter", candidate):
            if match.base_model and match.base_model in load_base_models():
                return match.base_model
    return None


def _score_candidate(
    query_tokens: frozenset[str],
    query_sizes: frozenset[str],
    entry_tokens: frozenset[str],
    entry_sizes: frozenset[str],
    is_instruct: bool,
) -> float:
    # Size tokens (e.g. 32b vs 8b, 70b vs 8b) must not conflict.
    if query_sizes and entry_sizes and not (query_sizes & entry_sizes):
        return 0.0
    q_core = query_tokens - _NOISE_TOKENS
    e_core = entry_tokens - _NOISE_TOKENS
    if not q_core or not e_core:
        return 0.0
    overlap = len(q_core & e_core)
    if overlap == 0:
        return 0.0
    union = len(q_core | e_core)
    jaccard = overlap / union
    # Strong bonus when every core query token appears in the candidate (e.g. llama-3.3-70b -> llama-3.3-70b-instruct).
    if q_core == e_core:
        return 0.96 if is_instruct else 0.98
    coverage = overlap / len(q_core)
    score = 0.6 * jaccard + 0.4 * coverage
    if query_sizes and entry_sizes and query_sizes == entry_sizes:
        score = min(0.95, score + 0.05)
    return score


def suggest_custom_base_model_candidates(
    model_provider: str,
    model_name: str,
    metadata: Mapping[str, Any] | None = None,
    *,
    limit: int = 5,
) -> list[ModelMatchCandidate]:
    """Return ranked models.dev base-model suggestions for a custom-provider row."""
    meta = metadata or {}
    base_models = load_base_models()
    exact_map, indexed_entries = _normalized_base_model_index()

    def score_queries(queries: list[str]) -> dict[str, float]:
        scores: dict[str, float] = {}

        def record(base_id: str, score: float) -> None:
            if base_id in base_models and score > scores.get(base_id, 0.0):
                scores[base_id] = score

        # 1. Exact OpenRouter provider lookup.
        if model_provider == "openrouter":
            for query in queries:
                if found := _match_openrouter_slug(query):
                    record(found, 1.0)

        # 2. Exact / normalized slug matches against base_models.json.
        for query in queries:
            lower = query.lower()
            if found := exact_map.get(lower):
                record(found, 1.0)
            normalized = _normalize_slug(query)
            for variant in (
                normalized,
                normalized.replace(".", "-"),
                _FAMILY_VERSION_JOIN_RE.sub(r"\1-\2", normalized),
            ):
                if found := exact_map.get(variant):
                    record(found, 0.97)
            # Also try OpenRouter slug lookup for LiteLLM/custom rows carrying vendor/model IDs.
            if "/" in query and (found := _match_openrouter_slug(query)):
                record(found, 0.96)

        # 3. Token-overlap fuzzy matching over chat base models.
        for query in queries:
            q_tokens, q_sizes = _tokenize_model_name(query)
            if not q_tokens:
                continue
            for base_id, _name, e_tokens, e_sizes, is_instruct in indexed_entries:
                score = _score_candidate(
                    q_tokens, q_sizes, e_tokens, e_sizes, is_instruct
                )
                if score >= _CANDIDATE_MIN_SCORE:
                    record(base_id, score)

        return scores

    # Prefer a recognized server-reported vLLM ``root`` (HF repo / model path)
    # over served compatibility aliases like ``model_name="gpt-4o"``.
    root_query = _non_empty_str(meta.get("root"))
    root_scores = score_queries([root_query]) if root_query else {}
    if max(root_scores.values(), default=0.0) >= _AUTO_SUGGEST_MIN_SCORE:
        best_scores = root_scores
    else:
        alias_queries: list[str] = []
        for value in (model_name, meta.get("id"), meta.get("model_name")):
            if (text := _non_empty_str(value)) and text != root_query:
                alias_queries.append(text)
        alias_queries = list(dict.fromkeys(alias_queries))
        best_scores = dict(root_scores)
        if alias_queries:
            for base_id, score in score_queries(alias_queries).items():
                if score > best_scores.get(base_id, 0.0):
                    best_scores[base_id] = score

    if not best_scores:
        return []

    ranked = sorted(
        best_scores.items(),
        key=lambda item: (-item[1], item[0]),
    )[:limit]
    return [
        ModelMatchCandidate(
            base_model=base_id,
            name=base_models[base_id].name,
            score=round(score, 4),
        )
        for base_id, score in ranked
    ]


def suggest_custom_base_model(
    model_provider: str,
    model_name: str,
    metadata: Mapping[str, Any] | None = None,
) -> str | None:
    """Return a high-confidence models.dev base model ID for auto-linking, else None."""
    candidates = suggest_custom_base_model_candidates(
        model_provider, model_name, metadata, limit=1
    )
    if candidates and candidates[0].score >= _AUTO_SUGGEST_MIN_SCORE:
        return candidates[0].base_model
    return None


def _positive_int(value: object) -> int | None:
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool) and value > 0
        else None
    )


def extract_server_reported_facts(
    model_provider: str, metadata: Mapping[str, Any] | None
) -> CatalogModelFacts:
    """Extract server-reported limits and capabilities from raw provider metadata.

    Supports standard LiteLLM-keyed metadata plus raw payloads from OpenRouter,
    vLLM, LiteLLM ``/model/info``, and Ollama ``/api/show``.
    """
    if not metadata:
        return CatalogModelFacts()
    base = CatalogModelFacts.from_metadata(metadata)
    max_input = base.max_input_tokens
    max_output = base.max_output_tokens
    supports_reasoning = base.supports_reasoning
    supports_vision = base.supports_vision
    reasoning_levels = base.reasoning_levels
    default_reasoning_level = base.default_reasoning_level

    # vLLM / OpenAI-compatible ``max_model_len``.
    if max_input is None:
        max_input = _positive_int(metadata.get("max_model_len"))

    # OpenRouter ``/api/v1/models`` fields.
    if max_input is None:
        max_input = _positive_int(metadata.get("context_length"))
    top_provider = metadata.get("top_provider")
    if isinstance(top_provider, Mapping):
        if max_input is None:
            max_input = _positive_int(top_provider.get("context_length"))
        if max_output is None:
            max_output = _positive_int(top_provider.get("max_completion_tokens"))
    architecture = metadata.get("architecture")
    if supports_vision is None and isinstance(architecture, Mapping):
        modalities = architecture.get("input_modalities")
        if isinstance(modalities, list):
            supports_vision = any(
                isinstance(m, str) and (m == "image" or m.startswith("image/"))
                for m in modalities
            )
    reasoning_block = metadata.get("reasoning")
    if isinstance(reasoning_block, Mapping):
        efforts = _parse_reasoning_levels(reasoning_block.get("supported_efforts"))
        if efforts is not None:
            if reasoning_levels is None:
                reasoning_levels = efforts
            if supports_reasoning is None:
                supports_reasoning = any(lvl != ReasoningLevel.OFF for lvl in efforts)

    # LiteLLM proxy ``/model/info`` nested ``model_info`` dict.
    model_info = metadata.get("model_info")
    if isinstance(model_info, Mapping):
        nested = CatalogModelFacts.from_metadata(model_info)
        max_input = max_input if max_input is not None else nested.max_input_tokens
        max_output = (
            max_output
            if max_output is not None
            else (
                nested.max_output_tokens
                if nested.max_output_tokens is not None
                else _positive_int(model_info.get("max_tokens"))
            )
        )
        if supports_reasoning is None:
            supports_reasoning = nested.supports_reasoning
        if supports_vision is None:
            supports_vision = nested.supports_vision
        if reasoning_levels is None:
            reasoning_levels = nested.reasoning_levels
        if default_reasoning_level is None:
            default_reasoning_level = nested.default_reasoning_level

    # Ollama ``/api/show`` nested ``ollama_show`` dict.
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

    del model_provider
    return CatalogModelFacts(
        max_input_tokens=max_input,
        max_output_tokens=max_output,
        supports_reasoning=supports_reasoning,
        supports_vision=supports_vision,
        reasoning_levels=reasoning_levels,
        default_reasoning_level=default_reasoning_level,
    )


def resolve_catalog_row_facts(
    model_provider: str,
    metadata: Mapping[str, Any] | None,
    *,
    matched_base_model: str | None = None,
) -> CatalogModelFacts:
    """Resolve effective model facts: linked models.dev profile -> server-reported -> None."""
    server_facts = extract_server_reported_facts(model_provider, metadata)
    if not matched_base_model:
        return server_facts
    profile = resolve_base_model_profile(matched_base_model)
    if profile is None:
        return server_facts
    linked = CatalogModelFacts.from_metadata(
        profile_to_catalog_metadata(profile, include_price=False)
    )
    return CatalogModelFacts(
        max_input_tokens=(
            linked.max_input_tokens
            if linked.max_input_tokens is not None
            else server_facts.max_input_tokens
        ),
        max_output_tokens=(
            linked.max_output_tokens
            if linked.max_output_tokens is not None
            else server_facts.max_output_tokens
        ),
        supports_reasoning=(
            linked.supports_reasoning
            if linked.supports_reasoning is not None
            else server_facts.supports_reasoning
        ),
        supports_vision=(
            linked.supports_vision
            if linked.supports_vision is not None
            else server_facts.supports_vision
        ),
        reasoning_levels=(
            linked.reasoning_levels
            if linked.reasoning_levels is not None
            else server_facts.reasoning_levels
        ),
        default_reasoning_level=(
            linked.default_reasoning_level
            if linked.default_reasoning_level is not None
            else server_facts.default_reasoning_level
        ),
    )
