"""Custom-provider suggestion ranking and search against bundled models.dev entries.

Suggestions are never applied automatically; users confirm a match explicitly.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.snapshot import (
    ResolvedModelProfile,
    load_all_chat_provider_profiles,
    load_base_models,
    load_provider_matching_models,
    lookup_provider_profile,
    max_input_tokens,
    non_empty_str,
    provider_profiles_by_base_model,
    resolve_base_model_profile,
    resolve_match_target_profile,
)

_CANDIDATE_MIN_SCORE = 0.45
_PARTIAL_MATCH_SCORE_CAP = 0.80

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


@dataclass(frozen=True, slots=True)
class ModelMatchCandidate:
    """One ranked bundled model suggestion (provider-specific when available)."""

    match_id: str
    base_model: str | None
    name: str | None
    score: float
    provider_slug: str | None = None
    provider_name: str | None = None
    provider_model_id: str | None = None
    input_cost_per_token: float | None = None
    output_cost_per_token: float | None = None
    has_long_context_pricing: bool = False
    max_input_tokens: int | None = None
    max_output_tokens: int | None = None
    reasoning_levels: tuple[ReasoningLevel, ...] | None = None


@dataclass(frozen=True, slots=True)
class _BaseModelIndex:
    """Precomputed token-key index over bundled chat base models."""

    exact_by_id: Mapping[str, str]
    by_tokens: Mapping[tuple[frozenset[str], frozenset[str]], tuple[str, ...]]
    instruct_only_by_tokens: Mapping[
        tuple[frozenset[str], frozenset[str]], tuple[str, ...]
    ]
    unsized_with_sized_siblings: frozenset[str]
    entries: tuple[tuple[str, frozenset[str], frozenset[str]], ...]


def candidate_from_profile(
    profile: ResolvedModelProfile, *, score: float = 1.0
) -> ModelMatchCandidate:
    """Build a display/API ``ModelMatchCandidate`` from a resolved bundled profile."""
    price = profile.price or {}
    return ModelMatchCandidate(
        match_id=profile.match_id,
        base_model=profile.base_model,
        name=profile.facts.name,
        score=round(score, 4),
        provider_slug=profile.provider_slug,
        provider_name=profile.provider_name,
        provider_model_id=profile.provider_model_id,
        input_cost_per_token=price.get("input_cost_per_token"),
        output_cost_per_token=price.get("output_cost_per_token"),
        has_long_context_pricing=any("_above_" in key for key in price),
        max_input_tokens=max_input_tokens(profile.facts),
        max_output_tokens=profile.facts.output_limit,
        reasoning_levels=profile.facts.reasoning_levels,
    )


def resolve_match_candidate(match_id: str) -> ModelMatchCandidate | None:
    """Resolve a stored ``match_id`` into its display candidate with provider and rates."""
    profile = resolve_match_target_profile(match_id)
    return candidate_from_profile(profile, score=1.0) if profile is not None else None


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
        if facts.type != "chat":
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
    canonical_lab_slug = _LAB_TO_PROVIDER_SLUG.get(lab, lab)
    ordered: list[str] = []
    if model_provider == "openrouter":
        ordered.append("openrouter")
    if canonical_lab_slug not in ordered:
        ordered.append(canonical_lab_slug)
    if "openrouter" not in ordered:
        ordered.append("openrouter")
    return tuple(ordered)


def _find_entry_in_provider(
    provider_slug: str,
    base_model: str,
    *,
    preferred_model_id: str | None = None,
) -> ResolvedModelProfile | None:
    """Find the best entry for ``base_model`` inside one bundled provider file."""
    models = load_provider_matching_models(provider_slug)
    if not models:
        return None
    if preferred_model_id:
        direct = lookup_provider_profile(provider_slug, preferred_model_id)
        if direct is not None and direct.base_model == base_model:
            return direct
    suffix = base_model.partition("/")[2].lower()
    matching = [p for p in models.values() if p.base_model == base_model]
    if not matching:
        return None
    matching.sort(
        key=lambda p: (
            p.price is None,
            (p.provider_model_id or "").lower() != suffix,
            p.provider_model_id or "",
        )
    )
    return matching[0]


def _pick_preferred_profile_for_base(
    model_provider: str,
    base_model: str,
    *,
    raw_model_name: str | None = None,
) -> ResolvedModelProfile | None:
    """Choose the best provider-specific bundled profile for ``base_model`` without scanning all files first."""
    for slug in _preferred_provider_slugs(model_provider, base_model):
        preferred_id = raw_model_name if slug == model_provider else None
        entry = _find_entry_in_provider(
            slug, base_model, preferred_model_id=preferred_id
        )
        if entry is not None and entry.price is not None:
            return entry
    # Fall back to any priced provider entry in the full bundled catalog.
    all_entries = provider_profiles_by_base_model().get(base_model, ())
    priced = [entry for entry in all_entries if entry.price is not None]
    if priced:
        priced.sort(key=lambda p: (p.provider_slug or "", p.provider_model_id or ""))
        return priced[0]
    # No priced provider entry exists: fall back to canonical base model (limits/reasoning only).
    return resolve_base_model_profile(base_model)


def _provider_sort_key(
    profile: ResolvedModelProfile,
    preferred_slugs: tuple[str, ...],
    raw_model_name: str | None,
) -> tuple[int, int, int, str, str]:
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
    return (
        0 if profile.price is not None else 1,
        pref_rank,
        exact_id,
        slug,
        profile.provider_model_id or "",
    )


def suggest_custom_base_model(
    model_provider: str,
    model_name: str,
    metadata: Mapping[str, Any] | None = None,
) -> str | None:
    """Return a unique high-confidence canonical ``base_model`` suggestion, else None.

    Suggestions are advisory only and are never applied automatically.
    """
    meta = metadata or {}
    root_query, alias_queries = _candidate_queries(model_name, meta)
    if root_query and (root_match := _exact_match_query(model_provider, root_query)):
        return root_match
    matches = [
        found
        for query in alias_queries
        if (found := _exact_match_query(model_provider, query)) is not None
    ]
    unique = list(dict.fromkeys(matches))
    return unique[0] if len(unique) == 1 else None


def suggest_top_custom_model_match(
    model_provider: str,
    model_name: str,
    metadata: Mapping[str, Any] | None = None,
) -> ModelMatchCandidate | None:
    """Return the top high-confidence provider-specific suggestion for an unmatched row, else None."""
    base_model = suggest_custom_base_model(model_provider, model_name, metadata)
    if base_model is None:
        return None
    profile = _pick_preferred_profile_for_base(
        model_provider, base_model, raw_model_name=model_name
    )
    return candidate_from_profile(profile, score=1.0) if profile is not None else None


def _search_bundled_match_candidates(
    query: str,
    *,
    model_provider: str,
    limit: int,
) -> list[ModelMatchCandidate]:
    """Search across all bundled provider entries and unpriced base models."""
    needle = query.strip().lower()
    if not needle:
        return []
    terms = [term for term in re.split(r"\s+", needle) if term]
    matches: list[tuple[tuple[int, int, int, str, str], ResolvedModelProfile]] = []

    by_base = provider_profiles_by_base_model()
    for profile in load_all_chat_provider_profiles():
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
        provider_hit = 0 if profile.provider_slug == model_provider else 1
        priced_rank = 0 if profile.price is not None else 1
        matches.append(
            (
                (
                    exact_hit,
                    priced_rank,
                    provider_hit,
                    profile.provider_slug or "",
                    profile.provider_model_id or "",
                ),
                profile,
            )
        )

    # Also include chat base models that have no bundled provider entry at all.
    for base_id, facts in load_base_models().items():
        if facts.type != "chat" or base_id in by_base:
            continue
        haystack = f"{base_id} {facts.name or ''}".lower()
        if not all(term in haystack for term in terms):
            continue
        profile = resolve_base_model_profile(base_id)
        if profile is None:
            continue
        exact_hit = 0 if needle == base_id.lower() else 1
        matches.append(((exact_hit, 2, 1, "", base_id), profile))

    matches.sort(key=lambda item: item[0])
    return [
        candidate_from_profile(profile, score=1.0 if key[0] == 0 else 0.75)
        for key, profile in matches[:limit]
    ]


def suggest_custom_base_model_candidates(
    model_provider: str,
    model_name: str,
    metadata: Mapping[str, Any] | None = None,
    *,
    query: str | None = None,
    limit: int = 20,
) -> list[ModelMatchCandidate]:
    """Return ranked provider-specific bundled model suggestions for a custom-provider row."""
    if query and query.strip():
        return _search_bundled_match_candidates(
            query, model_provider=model_provider, limit=limit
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

    best_scores: dict[str, float] = {}
    for q in queries:
        if exact_id := _exact_match_query(model_provider, q):
            best_scores[exact_id] = 1.0
        q_tokens, q_sizes = _tokenize_model_name(q)
        if not q_tokens:
            continue
        for base_id, e_tokens, e_sizes in index.entries:
            score = _rank_suggestion_score(q_tokens, q_sizes, e_tokens, e_sizes)
            if score >= _CANDIDATE_MIN_SCORE and score > best_scores.get(base_id, 0.0):
                best_scores[base_id] = score

    if not best_scores:
        return []

    ranked_bases = sorted(best_scores.items(), key=lambda item: (-item[1], item[0]))
    by_base = provider_profiles_by_base_model()
    results: list[ModelMatchCandidate] = []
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
        # For the top matched base model (especially high-confidence), expose multiple
        # provider entries so the user can choose their billing provider's rates.
        per_base_cap = max(1, limit - len(results)) if idx == 0 and score >= 1.0 else 3
        for profile in provider_entries[:per_base_cap]:
            if len(results) >= limit:
                break
            if profile.match_id in seen_match_ids:
                continue
            seen_match_ids.add(profile.match_id)
            results.append(candidate_from_profile(profile, score=score))
    return results
