"""Custom-provider models.dev matching and server-reported fact extraction."""

from collections.abc import Callable
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest

from tracecat.agent.catalog.custom_matching import (
    _exact_match_query,
    candidate_from_profile,
    expected_row_modality,
    resolve_auto_model_match,
    suggest_custom_base_model_candidates,
)
from tracecat.agent.catalog.enums import (
    CatalogMatchSource,
    CatalogMatchState,
    ReasoningLevel,
)
from tracecat.agent.catalog.reasoning import reads_anthropic_thinking
from tracecat.agent.catalog.server_facts import (
    compute_auto_model_match,
    compute_stored_auto_match,
    decode_discovered_model_metadata,
    decode_litellm_facts,
    decode_ollama_facts,
    extract_server_reported_facts,
    resolve_catalog_model_match,
    resolve_catalog_row_facts,
)
from tracecat.agent.catalog.snapshot import (
    catalog_facts_to_metadata,
    effective_profile_price_rates,
    load_provider_matching_models,
    provider_profiles_by_base_model,
    resolve_match_target_profile,
)
from tracecat.agent.catalog.types import CatalogModelFacts
from tracecat.agent.provider.discovery import enrich_discovered_gateway_models
from tracecat.agent.usage.pricing import cost_at_catalog_rates, is_priceable_rates
from tracecat.agent.usage.types import LLMUsage

_ORG_ID = UUID("00000000-0000-0000-0000-000000000001")
_SERVER_RATES = {"input_cost_per_token": 0.5, "output_cost_per_token": 0.5}


def _row_facts(
    metadata: dict[str, Any],
    provider: str = "custom-model-provider",
    matched_model_id: str | None = None,
    match_source: CatalogMatchSource | None = None,
) -> CatalogModelFacts:
    return resolve_catalog_row_facts(
        metadata,
        organization_id=_ORG_ID,
        model_provider=provider,
        matched_model_id=matched_model_id,
        match_source=match_source,
    )


def _auto_facts(
    provider: str, model_name: str, metadata: dict[str, Any]
) -> CatalogModelFacts:
    assignment = compute_stored_auto_match(provider, model_name, metadata)
    return _row_facts(
        metadata, provider, assignment.matched_model_id, assignment.match_source
    )


def _search(provider: str, name: str, metadata: dict[str, Any], query: str) -> list:
    return suggest_custom_base_model_candidates(
        provider, name, metadata, query=query, limit=10
    )


@pytest.mark.parametrize(
    ("provider", "model_name", "metadata", "base_model"),
    [
        ("openrouter", "anthropic/claude-sonnet-4.6", {"id": "anthropic/claude-sonnet-4.6"}, "anthropic/claude-sonnet-4-6"),
        ("vllm", "prod-qwen", {"id": "prod-qwen", "root": "Qwen/Qwen3-32B", "max_model_len": 32_768}, "alibaba/qwen3-32b"),
        # A recognized root wins over a compatibility alias in the served name.
        ("vllm", "gpt-4o", {"id": "gpt-4o", "root": "Qwen/Qwen3-32B", "max_model_len": 32_768}, "alibaba/qwen3-32b"),
        # A local path root falls back to the served model name.
        ("vllm", "qwen3-32b", {"id": "qwen3-32b", "root": "/models/v2"}, "alibaba/qwen3-32b"),
    ],
)  # fmt: skip
def test_auto_match_reads_served_name_and_root(
    provider: str, model_name: str, metadata: dict[str, Any], base_model: str
) -> None:
    profile = resolve_auto_model_match(provider, model_name, metadata)
    assert profile is not None
    assert profile.base_model == base_model
    assignment = compute_stored_auto_match(provider, model_name, metadata)
    assert assignment.matched_model_id == profile.stored_override_key
    assert assignment.match_source == "auto"
    candidates = suggest_custom_base_model_candidates(
        provider, model_name, metadata, limit=5
    )
    assert candidates[0].match_id == profile.match_id
    assert all(c.base_model != "openai/gpt-4o" for c in candidates)


def test_auto_matched_rows_carry_matched_facts() -> None:
    facts = _auto_facts(
        "openrouter",
        "anthropic/claude-sonnet-4.6",
        {"id": "anthropic/claude-sonnet-4.6"},
    )
    assert facts.max_input_tokens is not None and facts.max_input_tokens >= 200_000
    assert facts.price_rates is not None
    assert facts.reasoning_levels and ReasoningLevel.HIGH in facts.reasoning_levels

    served = {"id": "gpt-4o", "root": "Qwen/Qwen3-32B", "max_model_len": 32_768}
    vllm = _auto_facts("vllm", "gpt-4o", served)
    assert vllm.supports_reasoning is True
    assert (vllm.max_input_tokens, vllm.max_output_tokens) == (32_768, 16_384)


@pytest.mark.parametrize(
    ("provider", "model_name", "expected"),
    [
        ("ollama", "qwen3:32b", "alibaba/qwen3-32b"),
        ("ollama", "qwen3", None),
        ("ollama", "llama3:8b", None),
        ("ollama", "llama3.1:8b-instruct-q8_0", "meta/llama-3.1-8b-instruct"),
        ("ollama", "qwen2.5:72b-instruct-fp16", "alibaba/qwen2.5-72b-instruct"),
        ("ollama", "qwen2.5-coder:7b", None),
        ("ollama", "gemma3:4b-it-qat", "google/gemma-3-4b-it"),
        # Only an instruct sibling exists, so the bare name takes it.
        ("ollama", "gemma3:27b", "google/gemma-3-27b-it"),
        ("ollama", "llama3.3:70b", "meta/llama-3.3-70b-instruct"),
        ("ollama", "gpt-oss:20b-cloud", "openai/gpt-oss-20b"),
        ("ollama", "phi4-mini-reasoning", "microsoft/phi-4-mini-reasoning"),
        ("ollama", "deepseek-r1:7b", None),
        # An unsized Ollama family name never picks one of its sized models.
        ("ollama", "deepseek-r1", None),
        ("custom-model-provider", "meta-llama/Meta-Llama-3.1-70B-Instruct-AWQ", "meta/llama-3.1-70b-instruct"),
        ("custom-model-provider", "Qwen/Qwen2.5-72B-Instruct-GPTQ-Int4", "alibaba/qwen2.5-72b-instruct"),
        ("custom-model-provider", "mistralai/Mistral-7B-Instruct-v0.2", None),
        ("vllm", "Qwen/Qwen3-8B-FP8", "alibaba/qwen3-8b"),
        ("vllm", "neuralmagic/Meta-Llama-3.1-8B-Instruct-FP8", "meta/llama-3.1-8b-instruct"),
        ("vllm", "Qwen/Qwen3-4B-Thinking-2507", None),
        ("openrouter", "anthropic/claude-3.5-sonnet", "anthropic/claude-3-5-sonnet-20241022"),
        ("openrouter", "deepseek/deepseek-r1:free", "deepseek/deepseek-r1"),
        ("openrouter", "openai/gpt-5-chat", "openai/gpt-5-chat-latest"),
        ("litellm", "gpt-4o-mini-2024-07-18", "openai/gpt-4o-mini"),
        ("litellm", "claude-3.5-haiku", "anthropic/claude-3-5-haiku-20241022"),
        ("litellm", "gemini/gemini-2.5-pro", "google/gemini-2.5-pro"),
        ("litellm", "azure/gpt-4o", "openai/gpt-4o"),
        ("litellm", "bedrock/us.anthropic.claude-sonnet-4-20250514-v1:0", None),
        ("litellm", "text-embedding-3-small", "openai/text-embedding-3-small"),
        ("litellm", "gpt-4o-realtime-preview", None),
        ("litellm", "o3-mini-high", None),
        ("litellm", "ft:gpt-4o-mini:org::abc", None),
        ("litellm", "my-gpt", None),
    ],
)  # fmt: skip
def test_exact_match_query_by_served_name(
    provider: str, model_name: str, expected: str | None
) -> None:
    assert _exact_match_query(provider, model_name) == expected


def test_partial_variant_names_remain_manual_suggestions() -> None:
    for ollama_name in ("llama3:8b", "qwen2.5-coder:7b", "qwen2.5-vl:7b"):
        assert suggest_custom_base_model_candidates(
            "ollama", ollama_name, {"id": ollama_name}, limit=5
        )
    assert resolve_auto_model_match("ollama", "llama3:8b", {"id": "llama3:8b"}) is None


def test_candidates_are_bounded_and_searchable_by_provider() -> None:
    candidates = suggest_custom_base_model_candidates(
        "vllm", "Qwen/Qwen3-32B", {"id": "Qwen/Qwen3-32B"}, limit=5
    )
    assert 1 <= len(candidates) <= 5
    assert candidates[0].base_model == "alibaba/qwen3-32b"

    hits = _search(
        "custom-model-provider", "internal-alias", {}, "amazon-bedrock gpt-5.4"
    )
    assert any(c.match_id == "amazon-bedrock:openai.gpt-5.4" for c in hits)


def test_first_party_base_models_rank_above_resellers() -> None:
    by_base = provider_profiles_by_base_model()
    for base_id, slug in (
        ("anthropic/claude-opus-4-6", "anthropic"),
        ("openai/gpt-5.4", "openai"),
        ("google/gemini-2.5-pro", "google"),
    ):
        assert any(p.provider_slug == slug for p in by_base.get(base_id, ()))

    hits = _search("litellm", "claude-opus-4-6", {}, "claude-opus-4-6")
    assert hits[0].provider_slug == "anthropic"
    dated = resolve_auto_model_match("litellm", "claude-haiku-4-5-20251001", {})
    assert dated is not None and dated.provider_slug == "anthropic"


@pytest.mark.parametrize(
    ("provider", "model_name", "metadata", "expected_slug"),
    [
        # Cloud exact entries.
        ("bedrock", "eu-sonnet", {"inference_profile_id": "eu.anthropic.claude-sonnet-4-6"}, "amazon-bedrock"),
        ("vertex_ai", "vertex-claude", {"vertex_model": "claude-sonnet-4-6@default"}, "google-vertex"),
        ("azure_openai", "prod-gpt54", {"deployment_name": "gpt-5.4"}, "azure"),
        ("azure_openai", "gpt-4o", {"deployment_name": "unmapped-custom-deployment"}, "azure"),
        # Origin lab, including reasoning and -cf suffixes and embeddings.
        ("litellm", "claude-sonnet-4-6-high", {}, "anthropic"),
        ("litellm", "gpt-5.4-high", {}, "openai"),
        ("litellm", "claude-opus-4-6-cf", {}, "anthropic"),
        ("azure_ai", "claude-haiku-4-5-20251001", {"azure_ai_model_name": "claude-haiku-4-5-20251001"}, "anthropic"),
        ("litellm", "cohere/embed-v4.0", {"mode": "embedding"}, "cohere"),
        # Reference host.
        ("azure_openai", "my-friendly-alias", {"deployment_name": "gpt-5.4-prod"}, "azure"),
        ("litellm", "nvidia/llama-3.3-70b-instruct", {}, "openrouter"),
        ("openrouter", "anthropic/claude-opus-4-6", {}, "openrouter"),
        # Unmatched.
        ("litellm", "my-internal-finetune", {}, None),
        ("azure_openai", "custom-internal-name", {"deployment_name": "unmapped-custom-deployment"}, None),
        ("ollama", "qwen3", {}, None),
    ],
)  # fmt: skip
def test_auto_match_tiers(
    provider: str,
    model_name: str,
    metadata: dict[str, object],
    expected_slug: str | None,
) -> None:
    profile = compute_auto_model_match(
        metadata, model_provider=provider, model_name=model_name
    )
    assert (profile.provider_slug if profile else None) == expected_slug


def test_auto_match_never_picks_arbitrary_reseller() -> None:
    profile = compute_auto_model_match(
        {}, model_provider="litellm", model_name="deepseek-v4-flash"
    )
    if profile is not None:
        assert profile.provider_slug in {
            "deepseek",
            "openrouter",
            "amazon-bedrock",
            "google-vertex",
            "google-vertex-anthropic",
            "azure",
        }


def test_stored_override_key_survives_model_id_churn() -> None:
    profile = resolve_match_target_profile("anthropic:claude-opus-4-6")
    assert profile is not None
    key = "anthropic|anthropic/claude-opus-4-6|claude-opus-4-6"
    assert profile.stored_override_key == key
    assert resolve_match_target_profile(key) == profile

    churned = resolve_match_target_profile(f"{key}-old-renamed-id")
    assert churned is not None
    assert (churned.provider_slug, churned.base_model) == (
        "anthropic",
        "anthropic/claude-opus-4-6",
    )


@pytest.mark.parametrize(
    ("matched_model_id", "match_source", "state"),
    [
        # A vanished user override stays unpriced; a stale auto-match waits for sync.
        ("retired|anthropic/claude-opus-4-6|gone", CatalogMatchSource.USER, CatalogMatchState.UNAVAILABLE),
        ("retired|anthropic/claude-opus-4-6|gone", CatalogMatchSource.AUTO, CatalogMatchState.UNMATCHED),
        (None, None, CatalogMatchState.UNMATCHED),
    ],
)  # fmt: skip
def test_missing_stored_match_never_auto_matches_on_read(
    matched_model_id: str | None,
    match_source: CatalogMatchSource | None,
    state: CatalogMatchState,
) -> None:
    match = resolve_catalog_model_match(
        organization_id=_ORG_ID,
        model_provider="litellm",
        matched_model_id=matched_model_id,
        match_source=match_source,
    )
    assert match.state == state
    assert match.profile is None


def test_row_facts_price_from_the_stored_match_only() -> None:
    served = {"id": "gpt-5.4", "max_model_len": 100_000, **_SERVER_RATES}
    openai = resolve_match_target_profile("openai:gpt-5.4")
    assert openai is not None and openai.price is not None

    auto = _auto_facts("vllm", "gpt-5.4", served)
    assert auto.price_rates == dict(openai.price)
    assert auto.max_input_tokens == 100_000

    # Cleared and unmatched rows ignore server-reported rates.
    cleared = _row_facts(served, "vllm", None, CatalogMatchSource.USER)
    assert (cleared.price_rates, cleared.max_input_tokens) == (None, 100_000)
    unmatched = _row_facts({**served, "id": "internal-finetune-v1"}, "vllm")
    assert unmatched.price_rates is None
    vanished = _row_facts(served, "vllm", "gone:model", CatalogMatchSource.USER)
    assert (vanished.price_rates, vanished.target_model_name) == (None, None)

    bedrock = resolve_match_target_profile("amazon-bedrock:openai.gpt-5.4")
    assert bedrock is not None and bedrock.price is not None
    user = _row_facts(
        served, matched_model_id=bedrock.match_id, match_source=CatalogMatchSource.USER
    )
    assert user.price_rates == dict(bedrock.price)

    # Platform rows price from metadata; unmatched cloud rows stay unpriced.
    rates = {"input_cost_per_token": 1e-6, "output_cost_per_token": 2e-6}
    platform = resolve_catalog_row_facts(
        rates, organization_id=None, model_provider="openai"
    )
    assert platform.price_rates == rates
    assert _row_facts(rates, "bedrock").price_rates is None


def test_embedding_match_prices_input_only() -> None:
    metadata = {"mode": "embedding"}
    assignment = compute_stored_auto_match(
        "litellm", "text-embedding-3-small", metadata
    )
    assert assignment.matched_model_id is not None
    profile = resolve_match_target_profile(assignment.matched_model_id)
    assert profile is not None and profile.price is not None
    assert profile.facts.type == "embedding"
    assert is_priceable_rates(profile.price) is False
    assert effective_profile_price_rates(profile) is not None
    candidate = candidate_from_profile(profile)
    assert candidate.input_cost_per_token is not None
    assert candidate.output_cost_per_token is None

    facts = _auto_facts("litellm", "text-embedding-3-small", metadata)
    assert facts.price_rates is not None
    cost = cost_at_catalog_rates(LLMUsage(input_tokens=1_000_000), facts.price_rates)
    assert cost is not None and cost > 0


@pytest.mark.parametrize(
    ("matched_model_id", "target_model_name", "claude"),
    [
        # A reseller ID without "claude" whose base model is Claude.
        ("gitlab:duo-chat-sonnet-4-6", "anthropic/claude-sonnet-4-6", True),
        ("amazon-bedrock:qwen.qwen3-32b-v1:0", "alibaba/qwen3-32b", False),
        ("anthropic-proxy:not-a-real-model", None, False),
    ],
)
def test_claude_detection_uses_matched_base_model(
    matched_model_id: str, target_model_name: str | None, claude: bool
) -> None:
    facts = _row_facts({"id": "corp-alias"}, matched_model_id=matched_model_id)
    assert facts.target_model_name == target_model_name
    assert (
        reads_anthropic_thinking(
            model_provider="custom-model-provider",
            model_name=facts.target_model_name or "corp-alias",
        )
        is claude
    )


def test_match_id_validation_rejects_traversal_and_preserves_cache_size() -> None:
    before_size = load_provider_matching_models.cache_info().currsize
    for bad_id in (
        "../base_models:x",
        "../../../../../../../../etc/passwd:y",
        "/etc/x:y",
        "../../catalog/__init__:z",
        "unknown-provider-slug:model-1",
    ):
        assert resolve_match_target_profile(bad_id) is None
    assert load_provider_matching_models.cache_info().currsize == before_size


_USER_MATCH = CatalogMatchState.USER


@pytest.mark.parametrize(
    ("match_id", "state"),
    [
        pytest.param("302ai:qwen3-max-2025-09-23", _USER_MATCH, id="multi-threshold"),
        pytest.param("alibaba-cn:qwen-plus", _USER_MATCH, id="multi-threshold-reasoning"),
        pytest.param("tokenharbor:deepseek-v4-flash", _USER_MATCH, id="schedule"),
        pytest.param("qiniu-ai:qwen3-32b", _USER_MATCH, id="thinking-rates"),
        # Not a chat entry, so a chat row cannot use it at all.
        pytest.param("decisionmodels:s1-vision", CatalogMatchState.UNAVAILABLE, id="input-image-rates"),
    ],
)  # fmt: skip
def test_unpriceable_entries_are_left_unpriced(
    match_id: str, state: CatalogMatchState
) -> None:
    profile = resolve_match_target_profile(match_id)
    assert profile is not None
    candidate = candidate_from_profile(profile)
    assert candidate.input_cost_per_token is None
    assert candidate.output_cost_per_token is None
    assert candidate.has_long_context_pricing is False
    match = resolve_catalog_model_match(
        organization_id=_ORG_ID,
        model_provider="custom-model-provider",
        matched_model_id=profile.stored_override_key,
        match_source=CatalogMatchSource.USER,
    )
    assert match.state == state
    facts = _row_facts(
        {"id": "alias"},
        matched_model_id=profile.stored_override_key,
        match_source=CatalogMatchSource.USER,
    )
    assert facts.price_rates is None
    # A usable unpriced match still sizes the row.
    assert (facts.max_input_tokens is not None) is (state == _USER_MATCH)


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        # Reasoning tokens at $4/1M, other output at $1.20/1M.
        (LLMUsage(input_tokens=1_000, output_tokens=500, reasoning_tokens=300),
         1_000 * Decimal("4e-7") + 200 * Decimal("1.2e-6") + 300 * Decimal("4e-6")),
        # Past 256k input, the tier's reasoning and output rates apply.
        (LLMUsage(input_tokens=300_000, output_tokens=500, reasoning_tokens=300),
         300_000 * Decimal("1.2e-6") + 200 * Decimal("3.6e-6") + 300 * Decimal("1.2e-5")),
        (LLMUsage(input_tokens=1_000, output_tokens=500),
         1_000 * Decimal("4e-7") + 500 * Decimal("1.2e-6")),
        # Reasoning tokens beyond output tokens are clamped.
        (LLMUsage(input_tokens=1_000, output_tokens=500, reasoning_tokens=900),
         1_000 * Decimal("4e-7") + 500 * Decimal("4e-6")),
    ],
)  # fmt: skip
def test_separate_reasoning_rate_prices_reasoning_tokens(
    usage: LLMUsage, expected: Decimal
) -> None:
    profile = resolve_match_target_profile("alibaba:qwen-plus")
    assert profile is not None and profile.price is not None
    candidate = candidate_from_profile(profile)
    assert (
        candidate.output_cost_per_reasoning_token
        == profile.price["output_cost_per_reasoning_token"]
    )
    facts = _row_facts(
        {"id": "qwen-plus"},
        matched_model_id=profile.stored_override_key,
        match_source=CatalogMatchSource.USER,
    )
    assert facts.price_rates is not None
    assert cost_at_catalog_rates(usage, facts.price_rates) == expected


@pytest.mark.parametrize(
    ("provider", "model_name", "metadata", "modality"),
    [
        ("vllm", "BAAI/bge-m3", {"id": "BAAI/bge-m3", "root": "BAAI/bge-m3"}, "embedding"),
        ("ollama", "bge-m3", {"id": "bge-m3"}, "embedding"),
        # A reference to an entry of another type does not hide later references.
        ("vllm", "BAAI/bge-m3", {"id": "alibaba/happyhorse-1.0"}, "embedding"),
        # A recognized chat model beats "embed" in a deployment alias.
        ("azure_openai", "prod-embed", {"azure_model_id": "gpt-4o", "deployment_name": "prod-embed"}, "chat"),
        # Unrecognized names fall back to the name check.
        ("vllm", "my-embedder", {}, "embedding"),
    ],
)  # fmt: skip
def test_row_modality_comes_from_the_recognized_catalog_entry(
    provider: str, model_name: str, metadata: dict[str, str], modality: str
) -> None:
    assert expected_row_modality(provider, model_name, metadata) == modality


def test_embedding_and_chat_modalities_are_isolated() -> None:
    auto = resolve_auto_model_match(
        "vllm",
        "Qwen/Qwen3-Embedding-8B",
        {"id": "Qwen/Qwen3-Embedding-8B", "mode": "embedding"},
    )
    assert auto is not None and auto.base_model == "alibaba/qwen3-embedding-8b"
    # No "embed" in the name; the models.dev entry makes it an embedding.
    bge = resolve_auto_model_match("vllm", "BAAI/bge-m3", {"root": "BAAI/bge-m3"})
    assert bge is not None and bge.base_model == "baai/bge-m3"

    for metadata, kind in (({"mode": "embedding"}, "embedding"), ({}, "chat")):
        hits = _search("vllm", "my-model", metadata, "qwen3")
        assert hits
        for hit in hits:
            profile = resolve_match_target_profile(hit.match_id)
            assert profile is not None and profile.facts.type == kind

    assert _search("vllm", "my-chat", {}, "text-embedding-3-small") == []
    assert _search("vllm", "my-chat", {}, "gemini-2.5-flash-image") == []


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        pytest.param(
            {
                "id": "custom-lab/unmapped-model",
                "context_length": 131_072,
                "top_provider": {"max_completion_tokens": 16_384},
                "architecture": {"input_modalities": ["text", "image"]},
                "reasoning": {"supported_efforts": ["low", "medium", "high"]},
            },
            {
                "max_input_tokens": 131_072,
                "max_output_tokens": 16_384,
                "supports_vision": True,
                "reasoning_levels": (
                    ReasoningLevel.LOW,
                    ReasoningLevel.MEDIUM,
                    ReasoningLevel.HIGH,
                ),
            },
            id="openrouter-raw",
        ),
        pytest.param(
            {"id": "internal/custom", "max_model_len": 98_304},
            {"max_input_tokens": 98_304, "max_output_tokens": None},
            id="vllm-max-model-len",
        ),
        pytest.param(
            {"id": "internal-finetune-v1"},
            {"max_input_tokens": None, "reasoning_levels": None},
            id="unmapped",
        ),
    ],
)
def test_server_reported_facts_extraction(
    metadata: dict[str, object], expected: dict[str, object]
) -> None:
    facts = extract_server_reported_facts(metadata)
    for field, value in expected.items():
        assert getattr(facts, field) == value


def test_server_limits_win_and_matched_model_supplies_the_rest() -> None:
    served = {"id": "custom/qwen3-32b", "max_model_len": 32_768}
    linked = _row_facts(served, "vllm", "alibaba/qwen3-32b")
    assert (linked.max_input_tokens, linked.max_output_tokens) == (32_768, 16_384)
    unreported = _row_facts({"id": "custom/qwen3-32b"}, "vllm", "alibaba/qwen3-32b")
    assert unreported.max_input_tokens == 131_072

    # One reported effort and bad limits: the match supplies levels and vision.
    openrouter = _row_facts(
        decode_discovered_model_metadata(
            {
                "id": "openai/gpt-5",
                "context_length": "400000",
                "top_provider": {"context_length": 0, "max_completion_tokens": -5},
                "reasoning": {"supported_efforts": ["high"]},
                "architecture": {"input_modalities": ["text"]},
            }
        ),
        "openrouter",
        "openai/gpt-5",
    )
    assert openrouter.reasoning_levels is not None
    assert ReasoningLevel.MINIMAL in openrouter.reasoning_levels
    assert openrouter.supports_vision is True
    assert openrouter.max_input_tokens is not None

    # Reported capability flags lose to the match but apply once cleared.
    reported = {
        "id": "corp-gpt5",
        **catalog_facts_to_metadata(
            decode_litellm_facts(
                {
                    "max_input_tokens": 8_000,
                    "supports_reasoning": False,
                    "supports_vision": False,
                }
            )
        ),
    }
    matched = _row_facts(reported, "litellm", "openai/gpt-5")
    assert matched.max_input_tokens == 8_000
    assert (matched.supports_reasoning, matched.supports_vision) == (True, True)
    cleared = _row_facts(reported, "litellm", None, CatalogMatchSource.USER)
    assert (cleared.supports_reasoning, cleared.supports_vision) == (False, False)


@pytest.fixture
def gateway_responses(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[Callable[[httpx.Request], httpx.Response]], None]:
    def serve(handler: Callable[[httpx.Request], httpx.Response]) -> None:
        monkeypatch.setattr(
            "tracecat.agent.provider.discovery.create_outbound_http_client",
            lambda *, origin_url, timeout: httpx.AsyncClient(
                transport=httpx.MockTransport(handler), timeout=timeout
            ),
        )

    return serve


@pytest.mark.anyio
async def test_enrich_discovered_litellm_models_merges_model_info(
    gateway_responses: Callable[[Callable[[httpx.Request], httpx.Response]], None],
) -> None:
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        assert request.headers["authorization"] == "Bearer sk-litellm"
        model_info = {"max_input_tokens": 200_000, "supports_vision": True}
        return httpx.Response(
            200,
            json={"data": [{"model_name": "corp-claude", "model_info": model_info}]},
        )

    gateway_responses(handler)
    result = await enrich_discovered_gateway_models(
        "litellm",
        "https://litellm.example.com/proxy/v1",
        [{"id": "corp-claude"}, {"id": "other-model"}],
        api_key="sk-litellm",
    )

    assert seen_urls == ["https://litellm.example.com/proxy/model/info"]
    assert result.failed_model_ids == frozenset()
    assert "model_info" not in result.models[0]
    facts = extract_server_reported_facts(result.models[0])
    assert (facts.max_input_tokens, facts.supports_vision) == (200_000, True)
    assert "max_input_tokens" not in result.models[1]


@pytest.mark.anyio
async def test_enrich_discovered_ollama_models_merges_api_show(
    gateway_responses: Callable[[Callable[[httpx.Request], httpx.Response]], None],
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/show"
        if "plain-llama" in request.read().decode():
            capabilities, model_info = ["completion"], {"llama.context_length": 32_768}
        else:
            capabilities = ["completion", "tools", "thinking"]
            model_info = {"qwen3.context_length": 65_536}
        return httpx.Response(
            200, json={"capabilities": capabilities, "model_info": model_info}
        )

    gateway_responses(handler)
    result = await enrich_discovered_gateway_models(
        "ollama",
        "http://ollama.internal:11434/v1",
        [{"id": "local-qwen:32b"}, {"id": "plain-llama:8b"}],
    )

    assert result.failed_model_ids == frozenset()
    assert "ollama_show" not in result.models[0]
    thinking = extract_server_reported_facts(result.models[0])
    assert thinking.max_input_tokens == 65_536
    assert (thinking.supports_reasoning, thinking.supports_vision) == (True, False)
    # Capabilities without thinking run off-only so the model never gets think=True.
    plain = extract_server_reported_facts(result.models[1])
    assert plain.supports_reasoning is False
    assert plain.reasoning_levels == (ReasoningLevel.OFF,)
    # Without a capabilities list, reasoning stays unknown.
    unknown = decode_ollama_facts({"model_info": {"llama.context_length": 8192}})
    assert (unknown.supports_reasoning, unknown.reasoning_levels) == (None, None)


@pytest.mark.anyio
async def test_enrich_discovered_gateway_models_swallows_endpoint_errors(
    gateway_responses: Callable[[Callable[[httpx.Request], httpx.Response]], None],
) -> None:
    gateway_responses(lambda _: httpx.Response(404, json={"detail": "not found"}))
    result = await enrich_discovered_gateway_models(
        "litellm", "https://litellm.example.com/v1", [{"id": "corp-claude"}]
    )
    assert result.models == [{"id": "corp-claude"}]
    assert result.failed_model_ids == frozenset({"corp-claude"})
