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
_ISO_DATE_SUFFIX_RE = re.compile(r"-\d{4}-\d{2}-\d{2}$")
_REVISION_SUFFIX_RE = re.compile(r"-\d{3}$")
_QUANT_OR_TAG_RE = re.compile(
    r"^(?:i?q\d(?:_[a-z0-9]+)*|fp4|fp8|fp16|bf16|f16|f32|int4|int8|awq|gptq|gguf|qat|hf|latest|cloud|text)$"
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
    # Strip trailing quantization/tag segments (e.g. ``-AWQ``, ``-FP8``, ``-GPTQ-Int4``, ``-q4_K_M``).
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
    # Normalize dashed minor versions (``claude-3-5-sonnet`` -> ``claude-3.5-sonnet``).
    return _DASHED_VERSION_RE.sub(r"\1.\2", text)


def _tokenize_model_name(raw: str) -> tuple[frozenset[str], frozenset[str]]:
    """Return ``(core_tokens, size_tokens)`` after stripping quant, date, and revision tags."""
    normalized = _normalize_slug(raw)
    # Split joined family+version like "llama3.3" -> "llama-3.3", "qwen3" -> "qwen-3".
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
        else:
            tokens.add(tok)
    return frozenset(tokens), frozenset(sizes)


@functools.cache
def _normalized_base_model_index() -> tuple[
    Mapping[str, str],
    Mapping[str, str],
    tuple[tuple[str, str | None, frozenset[str], frozenset[str], bool], ...],
]:
    """Precompute exact lookups, unambiguous instruct aliases, and tokenized chat entries."""
    exact_map: dict[str, str] = {}
    instruct_candidates: dict[str, list[str]] = {}
    entries: list[tuple[str, str | None, frozenset[str], frozenset[str], bool]] = []
    for base_id, facts in load_base_models().items():
        if facts.type != "chat":
            continue
        suffix = base_id.partition("/")[2].lower()
        exact_map.setdefault(base_id.lower(), base_id)
        exact_map.setdefault(suffix, base_id)
        exact_map.setdefault(_DASHED_VERSION_RE.sub(r"\1.\2", suffix), base_id)
        for trim in ("-instruct", "-it"):
            if suffix.endswith(trim):
                trimmed = suffix[: -len(trim)]
                instruct_candidates.setdefault(trimmed, []).append(base_id)
                norm_trimmed = _DASHED_VERSION_RE.sub(r"\1.\2", trimmed)
                if norm_trimmed != trimmed:
                    instruct_candidates.setdefault(norm_trimmed, []).append(base_id)
        tokens, sizes = _tokenize_model_name(base_id)
        is_instruct = bool(tokens & _INSTRUCT_TOKENS)
        entries.append((base_id, facts.name, tokens, sizes, is_instruct))
    # Only expose a bare -> -instruct/-it alias when no bare model exists and the alias is unique.
    instruct_alias_map = {
        key: matches[0]
        for key, matches in instruct_candidates.items()
        if key not in exact_map and len(set(matches)) == 1
    }
    return exact_map, instruct_alias_map, tuple(entries)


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
    if not query_tokens or not entry_tokens:
        return 0.0
    overlap = len(query_tokens & entry_tokens)
    if overlap == 0:
        return 0.0
    # Auto-link only when sizes agree on both sides (or neither states a size) and
    # every name token agrees. A bare query without ``instruct``/``it`` may match an
    # instruct-only entry, but an explicit ``instruct``/``it`` query never drops it.
    if query_sizes == entry_sizes:
        if query_tokens == entry_tokens:
            return 0.98
        if (
            is_instruct
            and not (query_tokens & _INSTRUCT_TOKENS)
            and query_tokens == (entry_tokens - _INSTRUCT_TOKENS)
        ):
            return 0.96
    # Partial overlaps and one-sided size matches stay manual suggestions.
    union = len(query_tokens | entry_tokens)
    jaccard = overlap / union
    coverage = overlap / len(query_tokens)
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
    exact_map, instruct_alias_map, indexed_entries = _normalized_base_model_index()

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
                _FAMILY_VERSION_JOIN_RE.sub(r"\1-\2", normalized),
            ):
                if found := exact_map.get(variant):
                    record(found, 0.99)
                elif found := instruct_alias_map.get(variant):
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
    """Return a unique high-confidence models.dev base model ID for auto-linking, else None."""
    candidates = suggest_custom_base_model_candidates(
        model_provider, model_name, metadata, limit=2
    )
    if not candidates or candidates[0].score < _AUTO_SUGGEST_MIN_SCORE:
        return None
    # Never auto-link when top candidates tie on score.
    if len(candidates) >= 2 and candidates[0].score == candidates[1].score:
        return None
    return candidates[0].base_model
