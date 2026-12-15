"""Custom-provider suggestion ranking and search against bundled models.dev entries.

Suggestions are never applied automatically; users confirm a match explicitly.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, NamedTuple

from tracecat.agent.catalog.snapshot import (
    MATCHABLE_MODEL_TYPES,
    ResolvedModelProfile,
    load_all_matchable_provider_profiles,
    load_base_models,
    lookup_provider_profile,
    max_input_tokens,
    non_empty_str,
    provider_profiles_by_base_model,
    resolve_base_model_profile,
    resolve_match_target_profile,
)
from tracecat.agent.catalog.types import ModelMatchCandidateRead
from tracecat.agent.usage.pricing import has_long_context_tier, is_priceable_rates

_EXACT_MATCH_SCORE = 1.0
_CANDIDATE_MIN_SCORE = 0.45
_PARTIAL_MATCH_SCORE_CAP = 0.80
_SEARCH_PARTIAL_SCORE = 0.75
_SECONDARY_BASE_PROVIDER_LIMIT = 3

_SIZE_TOKEN_RE = re.compile(r"^\d+(?:\.\d+)?[bm]$")
_DATE_TOKEN_RE = re.compile(r"^\d{8}$")
_ISO_DATE_SUFFIX_RE = re.compile(r"-\d{4}-\d{2}-\d{2}$")
_REVISION_SUFFIX_RE = re.compile(r"-\d{3}$")
_QUANT_OR_TAG_RE = re.compile(
    r"^(?:i?q\d(?:_[a-z0-9]+)*|fp4|fp8|fp16|bf16|f16|f32|int4|int8|awq|gptq|gguf|qat|hf|latest|cloud|text|free)$"
)
_FAMILY_VERSION_JOIN_RE = re.compile(r"([a-z])(\d+(?:\.\d+)?)")
_DASHED_VERSION_RE = re.compile(r"(?<=[a-z]-)(\d+)-(\d+)(?=-|$)")
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9.]+")
_INSTRUCT_TOKENS = frozenset({"instruct", "it"})
_LEADING_VENDOR_PREFIXES = ("meta-",)
_LAB_TO_PROVIDER_SLUG: dict[str, str] = {
    "amazon": "amazon-bedrock",
    "microsoft": "azure",
    "fireworks": "fireworks-ai",
    "together": "togetherai",
}


class _ProviderRank(NamedTuple):
    unpriced: int
    preferred_provider: int
    exact_model_id: int
    provider_slug: str
    provider_model_id: str


class _SearchRank(NamedTuple):
    exact_hit: int
    type_tier: int
    pricing_tier: int
    provider_hit: int
    provider_slug: str
    entry_id: str


@dataclass(frozen=True, slots=True)
class _BaseModelIndex:
    """Precomputed token-key index over bundled matchable (chat and embedding) base models."""

    exact_by_id: Mapping[str, str]
    by_tokens: Mapping[tuple[frozenset[str], frozenset[str]], tuple[str, ...]]
    instruct_only_by_tokens: Mapping[
        tuple[frozenset[str], frozenset[str]], tuple[str, ...]
    ]
    unsized_with_sized_siblings: frozenset[str]
    entries: tuple[tuple[str, frozenset[str], frozenset[str]], ...]


def candidate_from_profile(
    profile: ResolvedModelProfile, *, score: float | None = None
) -> ModelMatchCandidateRead:
    """Build a ``ModelMatchCandidateRead`` from a resolved bundled profile.

    Pricing fields are populated only when ``is_priceable_rates`` passes so the
    shown rates always match what ``cost_at_catalog_rates`` will charge.
    """
    price = profile.price if is_priceable_rates(profile.price) else None
    return ModelMatchCandidateRead(
        match_id=profile.match_id,
        base_model=profile.base_model,
        name=profile.facts.name,
        score=round(score, 4) if score is not None else None,
        provider_slug=profile.provider_slug,
        provider_name=profile.provider_name,
        provider_model_id=profile.provider_model_id,
        input_cost_per_token=price.get("input_cost_per_token") if price else None,
        output_cost_per_token=price.get("output_cost_per_token") if price else None,
        has_long_context_pricing=has_long_context_tier(price),
        max_input_tokens=max_input_tokens(profile.facts),
        max_output_tokens=profile.facts.output_limit,
        reasoning_levels=(
            list(profile.facts.reasoning_levels)
            if profile.facts.reasoning_levels is not None
            else None
        ),
    )


def resolve_match_candidate(match_id: str | None) -> ModelMatchCandidateRead | None:
    """Resolve a stored ``match_id`` into its display entry with provider and rates."""
    if not match_id:
        return None
    profile = resolve_match_target_profile(match_id)
    return candidate_from_profile(profile) if profile is not None else None


def _strip_quant_and_tag_parts(raw: str) -> str:
    """Strip quantization/precision/tag tokens on ``:`` and ``-`` boundaries before tokenizing."""
    text = raw.strip().lower()
    # Handle Ollama ``name:tag`` splitting tag on ``-`` only so ``q4_k_m`` / ``q8_0`` stay intact.
    if ":" in text:
        base, _, tag = text.partition(":")
        tag_parts = [
            part for part in tag.split("-") if part and not _QUANT_OR_TAG_RE.match(part)
        ]
        text = f"{base}-{'-'.join(tag_parts)}" if tag_parts else base
    # Drop leading HuggingFace / provider org prefix for suffix comparison.
    if "/" in text:
        text = text.rsplit("/", 1)[1]
    parts = [
        part for part in text.split("-") if part and not _QUANT_OR_TAG_RE.match(part)
    ]
    text = "-".join(parts)
    for prefix in _LEADING_VENDOR_PREFIXES:
        if text.startswith(prefix) and len(text) > len(prefix):
            text = text[len(prefix) :]
    return text.replace("_", "-")


def _normalize_slug(raw: str) -> str:
    """Normalize a model identifier into comparable lowercase dash-separated form."""
    text = _strip_quant_and_tag_parts(raw)
    text = _ISO_DATE_SUFFIX_RE.sub("", text)
    text = _REVISION_SUFFIX_RE.sub("", text)
    return _DASHED_VERSION_RE.sub(r"\1.\2", text)


def _tokenize_model_name(raw: str) -> tuple[frozenset[str], frozenset[str]]:
    """Return ``(core_tokens, size_tokens)`` after stripping quant, date, and revision tags."""
    normalized = _normalize_slug(raw)
    expanded = _FAMILY_VERSION_JOIN_RE.sub(r"\1-\2", normalized)
    raw_tokens = [tok for tok in _TOKEN_SPLIT_RE.split(expanded) if tok]
    tokens: set[str] = set()
    sizes: set[str] = set()
    for tok in raw_tokens:
        if _DATE_TOKEN_RE.match(tok) or _QUANT_OR_TAG_RE.match(tok):
            continue
        if _SIZE_TOKEN_RE.match(tok):
            sizes.add(tok)
        tokens.add(tok)
    return frozenset(tokens), frozenset(sizes)


@functools.cache
def _base_model_index() -> _BaseModelIndex:
    exact_by_id: dict[str, str] = {}
    by_tokens_mut: dict[tuple[frozenset[str], frozenset[str]], list[str]] = {}
    instruct_mut: dict[tuple[frozenset[str], frozenset[str]], list[str]] = {}
    entries: list[tuple[str, frozenset[str], frozenset[str]]] = []

    for base_id, facts in load_base_models().items():
        if facts.type not in MATCHABLE_MODEL_TYPES:
            continue
        exact_by_id[base_id.lower()] = base_id
        tokens, sizes = _tokenize_model_name(base_id)
        if not tokens:
            continue
        entries.append((base_id, tokens, sizes))
        by_tokens_mut.setdefault((tokens, sizes), []).append(base_id)
        if tokens & _INSTRUCT_TOKENS:
            bare_key = (tokens - _INSTRUCT_TOKENS, sizes)
            instruct_mut.setdefault(bare_key, []).append(base_id)

    sized_entries = [(t, s) for _, t, s in entries if s]
    unsized_with_sized_siblings = frozenset(
        base_id
        for base_id, tokens, sizes in entries
        if not sizes and any(tokens < st for st, _ in sized_entries)
    )
    # Only drop instruct/it when no non-instruct base model exists under that token key.
    instruct_only = {
        key: tuple(matches)
        for key, matches in instruct_mut.items()
        if key not in by_tokens_mut
    }
    return _BaseModelIndex(
        exact_by_id=exact_by_id,
        by_tokens={k: tuple(v) for k, v in by_tokens_mut.items()},
        instruct_only_by_tokens=instruct_only,
        unsized_with_sized_siblings=unsized_with_sized_siblings,
        entries=tuple(entries),
    )


def _match_openrouter_slug(raw: str) -> str | None:
    """Resolve an OpenRouter model slug to its canonical ``base_model``."""
    candidates = [raw.strip()]
    if ":" in raw:
        candidates.append(raw.strip().partition(":")[0])
    base_models = load_base_models()
    for candidate in candidates:
        if match := lookup_provider_profile("openrouter", candidate):
            if match.base_model and match.base_model in base_models:
                return match.base_model
    return None


def _exact_match_query(model_provider: str, query: str) -> str | None:
    """Return a unique high-confidence canonical ``base_model`` for ``query``, else None.

    Drops ``instruct``/``it`` only when the base model exists solely in instruct form.
    On Ollama, refuses bare unsized family names that have sized siblings.
    """
    text = query.strip()
    if not text:
        return None
    if model_provider == "openrouter":
        if found := _match_openrouter_slug(text):
            return found

    index = _base_model_index()
    lower = text.lower()
    if found := index.exact_by_id.get(lower):
        return found

    tokens, sizes = _tokenize_model_name(text)
    if not tokens:
        return None

    candidate: str | None = None
    matches = index.by_tokens.get((tokens, sizes), ())
    if len(matches) == 1:
        candidate = matches[0]
    elif len(matches) > 1:
        # Disambiguate dated/latest siblings by exact suffix before normalized suffix.
        raw_suffix = lower.rsplit("/", 1)[-1]
        exact_raw = [m for m in matches if m.partition("/")[2].lower() == raw_suffix]
        if len(exact_raw) == 1:
            candidate = exact_raw[0]
        else:
            norm = _normalize_slug(text)
            exact_norm = [m for m in matches if m.partition("/")[2].lower() == norm]
            if len(exact_norm) == 1:
                candidate = exact_norm[0]
    elif not (tokens & _INSTRUCT_TOKENS):
        instruct_matches = index.instruct_only_by_tokens.get((tokens, sizes), ())
        if len(instruct_matches) == 1:
            candidate = instruct_matches[0]

    if candidate is None and "/" in text:
        candidate = _match_openrouter_slug(text)

    if (
        candidate is not None
        and model_provider == "ollama"
        and not sizes
        and candidate in index.unsized_with_sized_siblings
    ):
        return None
    return candidate


def _rank_suggestion_score(
    query_tokens: frozenset[str],
    query_sizes: frozenset[str],
    entry_tokens: frozenset[str],
    entry_sizes: frozenset[str],
) -> float:
    """Rank suggestions by token overlap; size conflicts score zero."""
    if query_sizes and entry_sizes and not (query_sizes & entry_sizes):
        return 0.0
    if not query_tokens or not entry_tokens:
        return 0.0
    overlap = len(query_tokens & entry_tokens)
    if overlap == 0:
        return 0.0
    union = len(query_tokens | entry_tokens)
    score = 0.6 * (overlap / union) + 0.4 * (overlap / len(query_tokens))
    return min(_PARTIAL_MATCH_SCORE_CAP, score)


def _candidate_queries(
    model_name: str, metadata: Mapping[str, Any]
) -> tuple[str | None, list[str]]:
    root_query = non_empty_str(metadata.get("root"))
    alias_queries: list[str] = []
    for value in (model_name, metadata.get("id"), metadata.get("model_name")):
        if (text := non_empty_str(value)) and text != root_query:
            alias_queries.append(text)
    return root_query, list(dict.fromkeys(alias_queries))


def _preferred_provider_slugs(model_provider: str, base_model: str) -> tuple[str, ...]:
    lab = base_model.partition("/")[0]
    canonical = _LAB_TO_PROVIDER_SLUG.get(lab, lab)
    candidates = (
        "openrouter" if model_provider == "openrouter" else None,
        canonical,
        "openrouter",
    )
    return tuple(dict.fromkeys(slug for slug in candidates if slug))


def _provider_sort_key(
    profile: ResolvedModelProfile,
    preferred_slugs: tuple[str, ...],
    raw_model_name: str | None,
) -> _ProviderRank:
    slug = profile.provider_slug or ""
    try:
        pref_rank = preferred_slugs.index(slug)
    except ValueError:
        pref_rank = len(preferred_slugs)
    exact_id = (
        0
        if raw_model_name
        and profile.provider_model_id
        and profile.provider_model_id.lower() == raw_model_name.lower()
        else 1
    )
    return _ProviderRank(
        unpriced=0 if is_priceable_rates(profile.price) else 1,
        preferred_provider=pref_rank,
        exact_model_id=exact_id,
        provider_slug=slug,
        provider_model_id=profile.provider_model_id or "",
    )


def _is_embedding_row(model_name: str, metadata: Mapping[str, Any] | None) -> bool:
    """Whether a custom catalog row represents an embedding model."""
    meta = metadata or {}
    for key in ("mode", "type"):
        value = meta.get(key)
        if isinstance(value, str) and value.strip().lower() == "embedding":
            return True
    capabilities = meta.get("capabilities")
    if isinstance(capabilities, list) and any(
        isinstance(cap, str) and cap.strip().lower() == "embedding"
        for cap in capabilities
    ):
        return True
    names = (model_name, meta.get("root"), meta.get("id"))
    return any(isinstance(name, str) and "embed" in name.lower() for name in names)


def _search_bundled_match_candidates(
    query: str,
    *,
    model_provider: str,
    prefer_embedding: bool = False,
    limit: int,
) -> list[ModelMatchCandidateRead]:
    """Search across bundled chat and embedding provider entries and unpriced base models."""
    needle = query.strip().lower()
    if not needle:
        return []
    terms = [term for term in re.split(r"\s+", needle) if term]
    preferred_type = "embedding" if prefer_embedding else "chat"
    matches: list[tuple[_SearchRank, ResolvedModelProfile]] = []

    by_base = provider_profiles_by_base_model()
    for profile in load_all_matchable_provider_profiles():
        haystack = " ".join(
            part
            for part in (
                profile.provider_slug,
                profile.provider_name,
                profile.provider_model_id,
                profile.base_model,
                profile.facts.name,
            )
            if part
        ).lower()
        if not all(term in haystack for term in terms):
            continue
        exact_hit = (
            0
            if (
                needle
                in {
                    (profile.provider_model_id or "").lower(),
                    (profile.base_model or "").lower(),
                    profile.match_id.lower(),
                }
            )
            else 1
        )
        matches.append(
            (
                _SearchRank(
                    exact_hit=exact_hit,
                    type_tier=0 if profile.facts.type == preferred_type else 1,
                    pricing_tier=0 if is_priceable_rates(profile.price) else 1,
                    provider_hit=0 if profile.provider_slug == model_provider else 1,
                    provider_slug=profile.provider_slug or "",
                    entry_id=profile.provider_model_id or "",
                ),
                profile,
            )
        )

    # Also include matchable base models that have no bundled provider entry at all.
    for base_id, facts in load_base_models().items():
        if facts.type not in MATCHABLE_MODEL_TYPES or base_id in by_base:
            continue
        haystack = f"{base_id} {facts.name or ''}".lower()
        if not all(term in haystack for term in terms):
            continue
        profile = resolve_base_model_profile(base_id)
        if profile is None:
            continue
        matches.append(
            (
                _SearchRank(
                    exact_hit=0 if needle == base_id.lower() else 1,
                    type_tier=0 if facts.type == preferred_type else 1,
                    pricing_tier=2,
                    provider_hit=1,
                    provider_slug="",
                    entry_id=base_id,
                ),
                profile,
            )
        )

    matches.sort(key=lambda item: item[0])
    return [
        candidate_from_profile(
            profile,
            score=_EXACT_MATCH_SCORE if rank.exact_hit == 0 else _SEARCH_PARTIAL_SCORE,
        )
        for rank, profile in matches[:limit]
    ]


def suggest_custom_base_model_candidates(
    model_provider: str,
    model_name: str,
    metadata: Mapping[str, Any] | None = None,
    *,
    query: str | None = None,
    limit: int = 20,
) -> list[ModelMatchCandidateRead]:
    """Return ranked provider-specific bundled model suggestions for a custom-provider row."""
    if query and query.strip():
        return _search_bundled_match_candidates(
            query,
            model_provider=model_provider,
            prefer_embedding=_is_embedding_row(model_name, metadata),
            limit=limit,
        )

    meta = metadata or {}
    index = _base_model_index()
    root_query, alias_queries = _candidate_queries(model_name, meta)

    # Prefer a recognized server-reported vLLM ``root`` over compatibility aliases.
    root_exact = _exact_match_query(model_provider, root_query) if root_query else None
    queries = (
        [root_query]
        if root_query and root_exact is not None
        else ([root_query] if root_query else []) + alias_queries
    )

    exact_hits: list[str] = []
    best_scores: dict[str, float] = {}
    for q in queries:
        if exact_id := _exact_match_query(model_provider, q):
            if exact_id not in exact_hits:
                exact_hits.append(exact_id)
        q_tokens, q_sizes = _tokenize_model_name(q)
        if not q_tokens:
            continue
        for base_id, e_tokens, e_sizes in index.entries:
            score = _rank_suggestion_score(q_tokens, q_sizes, e_tokens, e_sizes)
            if score >= _CANDIDATE_MIN_SCORE and score > best_scores.get(base_id, 0.0):
                best_scores[base_id] = score

    # Only a unique unambiguous exact match earns ``_EXACT_MATCH_SCORE`` (1.0).
    if len(exact_hits) == 1:
        best_scores[exact_hits[0]] = _EXACT_MATCH_SCORE
    else:
        for exact_id in exact_hits:
            best_scores[exact_id] = max(
                best_scores.get(exact_id, 0.0), _PARTIAL_MATCH_SCORE_CAP
            )

    if not best_scores:
        return []

    ranked_bases = sorted(best_scores.items(), key=lambda item: (-item[1], item[0]))
    by_base = provider_profiles_by_base_model()
    results: list[ModelMatchCandidateRead] = []
    seen_match_ids: set[str] = set()

    for idx, (base_id, score) in enumerate(ranked_bases):
        if len(results) >= limit:
            break
        preferred_slugs = _preferred_provider_slugs(model_provider, base_id)
        provider_entries = list(by_base.get(base_id, ()))
        if not provider_entries:
            if base_profile := resolve_base_model_profile(base_id):
                if base_profile.match_id not in seen_match_ids:
                    seen_match_ids.add(base_profile.match_id)
                    results.append(candidate_from_profile(base_profile, score=score))
            continue
        provider_entries.sort(
            key=lambda p: _provider_sort_key(p, preferred_slugs, model_name)
        )
        # Expose multiple provider entries for the top exact match so users can pick billing rates.
        per_base_cap = (
            max(1, limit - len(results))
            if idx == 0 and score >= _EXACT_MATCH_SCORE
            else _SECONDARY_BASE_PROVIDER_LIMIT
        )
        for profile in provider_entries[:per_base_cap]:
            if len(results) >= limit:
                break
            if profile.match_id in seen_match_ids:
                continue
            seen_match_ids.add(profile.match_id)
            results.append(candidate_from_profile(profile, score=score))
    return results


def suggest_top_custom_model_match(
    model_provider: str,
    model_name: str,
    metadata: Mapping[str, Any] | None = None,
) -> ModelMatchCandidateRead | None:
    """Return the first ranked candidate when it is a unique exact match, else None."""
    candidates = suggest_custom_base_model_candidates(
        model_provider, model_name, metadata, limit=1
    )
    top = candidates[0] if candidates else None
    return top if top is not None and top.score == _EXACT_MATCH_SCORE else None
