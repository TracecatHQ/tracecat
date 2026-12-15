"""Bundled model matching: provider-tier ranking, search, and best-effort auto-matching."""

from __future__ import annotations

import functools
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from tracecat.agent.catalog.snapshot import (
    MATCHABLE_MODEL_TYPES,
    REFERENCE_HOST_TIER,
    ProviderRank,
    ResolvedModelProfile,
    effective_profile_price_rates,
    load_all_matchable_provider_profiles,
    load_base_models,
    lookup_provider_profile,
    max_input_tokens,
    non_empty_str,
    provider_profiles_by_base_model,
    provider_rank,
    provider_tier,
    resolve_base_model_profile,
)
from tracecat.agent.catalog.types import ModelMatchCandidateRead, model_references
from tracecat.agent.usage.pricing import has_long_context_tier

_EXACT_MATCH_SCORE = 1.0
_CANDIDATE_MIN_SCORE = 0.45
_AUTO_MATCH_MIN_SCORE = 0.55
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


@dataclass(frozen=True, slots=True)
class _BaseModelIndex:
    """Precomputed token-key index over bundled matchable (chat and embedding) base models."""

    exact_by_id: Mapping[str, str]
    by_tokens: Mapping[tuple[frozenset[str], frozenset[str]], tuple[str, ...]]
    instruct_only_by_tokens: Mapping[
        tuple[frozenset[str], frozenset[str]], tuple[str, ...]
    ]
    unsized_with_sized_siblings: frozenset[str]
    entries: tuple[tuple[str, str, frozenset[str], frozenset[str]], ...]
    type_by_id: Mapping[str, str]


def candidate_from_profile(
    profile: ResolvedModelProfile, *, score: float | None = None
) -> ModelMatchCandidateRead:
    """Build a ``ModelMatchCandidateRead`` from a resolved bundled profile.

    Pricing fields are populated only when ``effective_profile_price_rates``
    passes so shown rates always match what ``cost_at_catalog_rates`` charges.
    """
    effective = effective_profile_price_rates(profile)
    raw_price = profile.price if effective is not None else None
    return ModelMatchCandidateRead(
        match_id=profile.match_id,
        base_model=profile.base_model,
        name=profile.facts.name,
        score=round(score, 4) if score is not None else None,
        provider_slug=profile.provider_slug,
        provider_name=profile.provider_name,
        provider_model_id=profile.provider_model_id,
        input_cost_per_token=(
            raw_price.get("input_cost_per_token") if raw_price else None
        ),
        output_cost_per_token=(
            raw_price.get("output_cost_per_token") if raw_price else None
        ),
        output_cost_per_reasoning_token=(
            raw_price.get("output_cost_per_reasoning_token") if raw_price else None
        ),
        has_long_context_pricing=has_long_context_tier(effective),
        max_input_tokens=max_input_tokens(profile.facts),
        max_output_tokens=profile.facts.output_limit,
        reasoning_levels=(
            list(profile.facts.reasoning_levels)
            if profile.facts.reasoning_levels is not None
            else None
        ),
    )


def is_embedding_row(
    model_provider: str, model_name: str, metadata: Mapping[str, Any] | None
) -> bool:
    """Whether a catalog row represents an embedding model."""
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
    # The models.dev entry a reference names decides; names only as a fallback.
    if (
        recognized := _recognized_model_type(model_provider, model_name, meta)
    ) is not None:
        return recognized == "embedding"
    return any(
        "embed" in name.lower()
        for name in model_references(model_provider, meta, model_name)
    )


def _recognized_model_type(
    model_provider: str, model_name: str, metadata: Mapping[str, Any]
) -> str | None:
    """models.dev type of the first bundled entry a row reference exactly names."""
    type_by_id = _base_model_index().type_by_id
    for reference in model_references(model_provider, metadata, model_name):
        if base_model := _exact_match_query(model_provider, reference):
            return type_by_id.get(base_model)
    return None


def expected_row_modality(
    model_provider: str, model_name: str, metadata: Mapping[str, Any] | None
) -> str:
    """Return ``'embedding'`` for embedding rows, else ``'chat'``."""
    return (
        "embedding"
        if is_embedding_row(model_provider, model_name, metadata)
        else "chat"
    )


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
    entries: list[tuple[str, str, frozenset[str], frozenset[str]]] = []
    type_by_id: dict[str, str] = {}

    for base_id, facts in load_base_models().items():
        if facts.type not in MATCHABLE_MODEL_TYPES:
            continue
        exact_by_id[base_id.lower()] = base_id
        type_by_id[base_id] = facts.type
        tokens, sizes = _tokenize_model_name(base_id)
        if not tokens:
            continue
        entries.append((base_id, facts.type, tokens, sizes))
        by_tokens_mut.setdefault((tokens, sizes), []).append(base_id)
        if tokens & _INSTRUCT_TOKENS:
            bare_key = (tokens - _INSTRUCT_TOKENS, sizes)
            instruct_mut.setdefault(bare_key, []).append(base_id)

    sized_entries = [(t, s) for _, _, t, s in entries if s]
    unsized_with_sized_siblings = frozenset(
        base_id
        for base_id, _, tokens, sizes in entries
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
        type_by_id=type_by_id,
    )


def _match_openrouter_slug(raw: str, *, target_type: str | None = None) -> str | None:
    """Resolve an OpenRouter model slug to its canonical ``base_model``."""
    candidates = [raw.strip()]
    if ":" in raw:
        candidates.append(raw.strip().partition(":")[0])
    base_models = load_base_models()
    for candidate in candidates:
        if match := lookup_provider_profile("openrouter", candidate):
            if match.base_model and match.base_model in base_models:
                if target_type is None or match.facts.type == target_type:
                    return match.base_model
    return None


def _exact_match_query(
    model_provider: str, query: str, *, target_type: str | None = None
) -> str | None:
    """Return a unique high-confidence canonical ``base_model`` for ``query``, else None.

    Drops ``instruct``/``it`` only when the base model exists solely in instruct form.
    On Ollama, refuses bare unsized family names that have sized siblings.
    """
    text = query.strip()
    if not text:
        return None
    if model_provider == "openrouter":
        if found := _match_openrouter_slug(text, target_type=target_type):
            return found

    index = _base_model_index()
    lower = text.lower()
    if found := index.exact_by_id.get(lower):
        if target_type is None or index.type_by_id.get(found) == target_type:
            return found

    tokens, sizes = _tokenize_model_name(text)
    if not tokens:
        return None

    def _filter_type(ids: tuple[str, ...]) -> list[str]:
        if target_type is None:
            return list(ids)
        return [m for m in ids if index.type_by_id.get(m) == target_type]

    candidate: str | None = None
    matches = _filter_type(index.by_tokens.get((tokens, sizes), ()))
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
        instruct_matches = _filter_type(
            index.instruct_only_by_tokens.get((tokens, sizes), ())
        )
        if len(instruct_matches) == 1:
            candidate = instruct_matches[0]

    if candidate is None and "/" in text:
        candidate = _match_openrouter_slug(text, target_type=target_type)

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
    model_provider: str, model_name: str, metadata: Mapping[str, Any]
) -> tuple[str | None, list[str]]:
    refs = model_references(model_provider, metadata, model_name)
    root_query = non_empty_str(metadata.get("root"))
    if root_query is not None:
        return root_query, [ref for ref in refs if ref != root_query]
    return None, refs


def _query_plan(
    model_provider: str,
    model_name: str,
    metadata: Mapping[str, Any] | None,
    *,
    target_type: str,
) -> tuple[list[str], list[str]]:
    """Return ``(queries, exact_hits)`` preferring a recognized vLLM ``root``."""
    root_query, alias_queries = _candidate_queries(
        model_provider, model_name, metadata or {}
    )
    if root_query is not None:
        root_exact = _exact_match_query(
            model_provider, root_query, target_type=target_type
        )
        if root_exact is not None:
            return [root_query], [root_exact]
    queries = ([root_query] if root_query else []) + alias_queries
    exact_hits: list[str] = []
    for q in queries:
        if exact_id := _exact_match_query(model_provider, q, target_type=target_type):
            if exact_id not in exact_hits:
                exact_hits.append(exact_id)
    return queries, exact_hits


def _search_bundled_match_candidates(
    query: str,
    *,
    model_provider: str,
    target_type: str,
    limit: int,
) -> list[ModelMatchCandidateRead]:
    """Search bundled entries of ``target_type`` sorted by the unified provider-tier key."""
    needle = query.strip().lower()
    if not needle:
        return []
    terms = [term for term in re.split(r"\s+", needle) if term]
    matches: list[tuple[tuple[int, ProviderRank], ResolvedModelProfile]] = []

    by_base = provider_profiles_by_base_model()
    for profile in load_all_matchable_provider_profiles():
        if profile.facts.type != target_type:
            continue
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
                (exact_hit, provider_rank(profile, row_provider=model_provider)),
                profile,
            )
        )

    # Also include matchable base models of the same modality without any provider entry.
    for base_id, facts in load_base_models().items():
        if facts.type != target_type or base_id in by_base:
            continue
        haystack = f"{base_id} {facts.name or ''}".lower()
        if not all(term in haystack for term in terms):
            continue
        profile = resolve_base_model_profile(base_id)
        if profile is None:
            continue
        exact_hit = 0 if needle == base_id.lower() else 1
        matches.append(
            (
                (exact_hit, provider_rank(profile, row_provider=model_provider)),
                profile,
            )
        )

    matches.sort(key=lambda item: item[0])
    return [
        candidate_from_profile(
            profile,
            score=_EXACT_MATCH_SCORE if rank[0] == 0 else _SEARCH_PARTIAL_SCORE,
        )
        for rank, profile in matches[:limit]
    ]


def _derive_auto_base_model(
    model_provider: str,
    model_name: str,
    metadata: Mapping[str, Any] | None,
    *,
    target_type: str,
) -> str | None:
    """Derive a best-effort canonical ``base_model`` of ``target_type`` without overfitting.

    Prefers a unique exact match (vLLM ``root`` taking precedence when recognized).
    Otherwise accepts a high-confidence ranked match where every core token of
    the base model appears in the query (handling reasoning suffixes like
    ``-high``, ``-cf``, or Azure deployment names without guessing unsized
    parameter variants or unrelated families).
    """
    index = _base_model_index()
    queries, exact_hits = _query_plan(
        model_provider, model_name, metadata, target_type=target_type
    )
    if len(exact_hits) == 1:
        return exact_hits[0]

    # Best-effort subset match for suffixed/deployment aliases (e.g. -high, -cf, -prod).
    ranked: list[tuple[float, int, frozenset[str], frozenset[str], str]] = []
    seen_bases: set[str] = set()
    for q in queries:
        q_tokens, q_sizes = _tokenize_model_name(q)
        if not q_tokens:
            continue
        for base_id, entry_type, e_tokens, e_sizes in index.entries:
            if entry_type != target_type or base_id in seen_bases:
                continue
            if (q_sizes and e_sizes and not (q_sizes & e_sizes)) or (
                not q_sizes and e_sizes
            ):
                continue
            bare_tokens = e_tokens - _INSTRUCT_TOKENS
            is_subset = e_tokens <= q_tokens or (
                bare_tokens <= q_tokens
                and (bare_tokens, e_sizes) in index.instruct_only_by_tokens
            )
            if not is_subset:
                continue
            score = _rank_suggestion_score(q_tokens, q_sizes, e_tokens, e_sizes)
            if score >= _AUTO_MATCH_MIN_SCORE:
                ranked.append((score, len(e_tokens), e_tokens, e_sizes, base_id))
                seen_bases.add(base_id)

    if not ranked:
        return None
    ranked.sort(key=lambda item: (-item[0], -item[1], len(item[4]), item[4]))
    best_score, best_len, best_tokens, best_sizes, best_id = ranked[0]
    tied = [item for item in ranked if item[0] == best_score and item[1] == best_len]
    # Dated siblings share the same normalized (tokens, sizes); pick the shortest canonical ID.
    if all(item[2] == best_tokens and item[3] == best_sizes for item in tied):
        return best_id
    return None


def resolve_auto_model_match(
    model_provider: str,
    model_name: str,
    metadata: Mapping[str, Any] | None = None,
) -> ResolvedModelProfile | None:
    """Resolve origin-lab or reference-host bundled match for a catalog row.

    Never auto-picks a Tier 3 reseller entry. Enforces modality isolation
    (chat rows match chat entries; embedding rows match embedding entries).
    """
    target_type = expected_row_modality(model_provider, model_name, metadata)
    base_model = _derive_auto_base_model(
        model_provider, model_name, metadata, target_type=target_type
    )
    if base_model is None:
        return None
    eligible = [
        profile
        for profile in provider_profiles_by_base_model().get(base_model, ())
        if profile.facts.type == target_type
        and provider_tier(
            profile.provider_slug,
            base_model=base_model,
            row_provider=model_provider,
        )
        <= REFERENCE_HOST_TIER
    ]
    if not eligible:
        return None
    eligible.sort(
        key=lambda p: provider_rank(
            p, row_provider=model_provider, raw_model_name=model_name
        )
    )
    return eligible[0]


def suggest_custom_base_model_candidates(
    model_provider: str,
    model_name: str,
    metadata: Mapping[str, Any] | None = None,
    *,
    query: str | None = None,
    limit: int = 20,
) -> list[ModelMatchCandidateRead]:
    """Return ranked provider-specific bundled model override options for a catalog row."""
    target_type = expected_row_modality(model_provider, model_name, metadata)
    if query and query.strip():
        return _search_bundled_match_candidates(
            query,
            model_provider=model_provider,
            target_type=target_type,
            limit=limit,
        )

    index = _base_model_index()
    queries, exact_hits = _query_plan(
        model_provider, model_name, metadata, target_type=target_type
    )

    best_scores: dict[str, float] = {}
    for q in queries:
        q_tokens, q_sizes = _tokenize_model_name(q)
        if not q_tokens:
            continue
        for base_id, entry_type, e_tokens, e_sizes in index.entries:
            if entry_type != target_type:
                continue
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
        provider_entries = [
            p for p in by_base.get(base_id, ()) if p.facts.type == target_type
        ]
        if not provider_entries:
            if base_profile := resolve_base_model_profile(base_id):
                if (
                    base_profile.facts.type == target_type
                    and base_profile.match_id not in seen_match_ids
                ):
                    seen_match_ids.add(base_profile.match_id)
                    results.append(candidate_from_profile(base_profile, score=score))
            continue
        provider_entries.sort(
            key=lambda p: provider_rank(
                p, row_provider=model_provider, raw_model_name=model_name
            )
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
