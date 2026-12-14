"""Custom-provider matching against bundled canonical models.dev base models."""

from __future__ import annotations

import functools
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from tracecat.agent.catalog.snapshot import (
    load_base_models,
    lookup_provider_profile,
    non_empty_str,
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


@dataclass(frozen=True, slots=True)
class ModelMatchCandidate:
    """One ranked models.dev base-model suggestion for a custom-provider row."""

    base_model: str
    name: str | None
    score: float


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


def _auto_match_query(model_provider: str, query: str) -> str | None:
    """Auto-link when exactly one base model has the query's normalized token key.

    Drops ``instruct``/``it`` only when the base model exists solely in instruct form.
    On Ollama, refuses to auto-link bare unsized family names that have sized siblings.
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
    """Rank manual suggestions by token overlap; size conflicts score zero."""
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


def suggest_custom_base_model(
    model_provider: str,
    model_name: str,
    metadata: Mapping[str, Any] | None = None,
) -> str | None:
    """Return a unique high-confidence models.dev base model ID for auto-linking, else None."""
    meta = metadata or {}
    root_query, alias_queries = _candidate_queries(model_name, meta)
    if root_query and (root_match := _auto_match_query(model_provider, root_query)):
        return root_match
    matches = [
        found
        for query in alias_queries
        if (found := _auto_match_query(model_provider, query)) is not None
    ]
    unique = list(dict.fromkeys(matches))
    return unique[0] if len(unique) == 1 else None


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
    index = _base_model_index()
    root_query, alias_queries = _candidate_queries(model_name, meta)

    # Prefer a recognized server-reported vLLM ``root`` over compatibility aliases.
    root_auto = _auto_match_query(model_provider, root_query) if root_query else None
    queries = (
        [root_query]
        if root_query and root_auto is not None
        else ([root_query] if root_query else []) + alias_queries
    )

    best_scores: dict[str, float] = {}
    for query in queries:
        if auto_id := _auto_match_query(model_provider, query):
            best_scores[auto_id] = 1.0
        q_tokens, q_sizes = _tokenize_model_name(query)
        if not q_tokens:
            continue
        for base_id, e_tokens, e_sizes in index.entries:
            score = _rank_suggestion_score(q_tokens, q_sizes, e_tokens, e_sizes)
            if score >= _CANDIDATE_MIN_SCORE and score > best_scores.get(base_id, 0.0):
                best_scores[base_id] = score

    if not best_scores:
        return []

    ranked = sorted(best_scores.items(), key=lambda item: (-item[1], item[0]))[:limit]
    return [
        ModelMatchCandidate(
            base_model=base_id,
            name=base_models[base_id].name,
            score=round(score, 4),
        )
        for base_id, score in ranked
    ]
