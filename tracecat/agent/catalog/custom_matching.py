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

_AUTO_SUGGEST_MIN_SCORE = 0.85
_CANDIDATE_MIN_SCORE = 0.45
_PARTIAL_MATCH_SCORE_CAP = 0.80
_SIZE_TOKEN_RE = re.compile(r"^\d+(?:\.\d+)?[bm]$")
_DATE_TOKEN_RE = re.compile(r"^\d{8}$")
_OLLAMA_QUANT_RE = re.compile(
    r"^(?:q\d[_a-z0-9]*|fp16|fp8|bf16|f16|f32|int\d+|awq|gptq|gguf|latest|text|cloud)$"
)
_FAMILY_VERSION_JOIN_RE = re.compile(r"([a-z])(\d+(?:\.\d+)?)")
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9.]+")
_NOISE_TOKENS = frozenset(
    {"instruct", "chat", "it", "hf", "gguf", "fp8", "fp16", "bf16", "latest"}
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
    return text.replace("_", "-")


def _tokenize_model_name(raw: str) -> tuple[frozenset[str], frozenset[str]]:
    """Return ``(all_tokens, size_tokens)`` for fuzzy matching."""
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


def _core_name_tokens(tokens: frozenset[str]) -> frozenset[str]:
    """Strip tag, quantization, and date tokens so distinguishing family tokens stay."""
    return frozenset(
        tok
        for tok in tokens
        if tok not in _NOISE_TOKENS
        and not _OLLAMA_QUANT_RE.match(tok)
        and not _DATE_TOKEN_RE.match(tok)
    )


@functools.cache
def _normalized_base_model_index() -> tuple[
    Mapping[str, str],
    tuple[tuple[str, str | None, frozenset[str], frozenset[str], bool], ...],
]:
    """Precompute exact normalized lookups and tokenized entries for ``base_models.json``."""
    exact_map: dict[str, str] = {}
    entries: list[tuple[str, str | None, frozenset[str], frozenset[str], bool]] = []
    for base_id, facts in load_base_models().items():
        if facts.type != "chat":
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
        if match := lookup_provider_profile("openrouter", candidate):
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
    q_core = _core_name_tokens(query_tokens)
    e_core = _core_name_tokens(entry_tokens)
    if not q_core or not e_core:
        return 0.0
    overlap = len(q_core & e_core)
    if overlap == 0:
        return 0.0
    # Auto-link only when name tokens agree with nothing left over except size,
    # quantization, date, and tag tokens.
    q_name = q_core - query_sizes
    e_name = e_core - entry_sizes
    if q_name and q_name == e_name:
        if query_sizes == entry_sizes:
            return 0.96 if is_instruct else 0.98
        return 0.92 if is_instruct else 0.94
    # Partial overlaps (extra tokens such as guard, coder, or vl) stay manual suggestions.
    union = len(q_core | e_core)
    jaccard = overlap / union
    coverage = overlap / len(q_core)
    score = 0.6 * jaccard + 0.4 * coverage
    if query_sizes and entry_sizes and query_sizes == entry_sizes:
        score += 0.05
    return min(_PARTIAL_MATCH_SCORE_CAP, score)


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
    root_query = non_empty_str(meta.get("root"))
    root_scores = score_queries([root_query]) if root_query else {}
    if max(root_scores.values(), default=0.0) >= _AUTO_SUGGEST_MIN_SCORE:
        best_scores = root_scores
    else:
        alias_queries: list[str] = []
        for value in (model_name, meta.get("id"), meta.get("model_name")):
            if (text := non_empty_str(value)) and text != root_query:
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
