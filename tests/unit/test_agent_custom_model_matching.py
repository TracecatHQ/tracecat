"""Custom-provider models.dev matching and server-reported fact extraction."""

import httpx
import pytest

from tracecat.agent.catalog.custom_matching import (
    suggest_custom_base_model,
    suggest_custom_base_model_candidates,
)
from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.server_facts import (
    extract_server_reported_facts,
    resolve_catalog_row_facts,
)
from tracecat.agent.provider.discovery import enrich_discovered_gateway_models


def test_openrouter_slug_matches_known_model_without_admin_input() -> None:
    suggested = suggest_custom_base_model(
        "openrouter",
        "anthropic/claude-sonnet-4.6",
        {"id": "anthropic/claude-sonnet-4.6"},
    )
    assert suggested == "anthropic/claude-sonnet-4-6"

    facts = resolve_catalog_row_facts(
        {"id": "anthropic/claude-sonnet-4.6"},
        matched_base_model=suggested,
    )
    assert facts.max_input_tokens is not None and facts.max_input_tokens >= 200_000
    assert facts.max_output_tokens is not None and facts.max_output_tokens > 0
    assert (
        facts.reasoning_levels is not None
        and ReasoningLevel.HIGH in facts.reasoning_levels
    )


def test_vllm_root_hf_repo_suggests_base_model() -> None:
    metadata = {"id": "prod-qwen", "root": "Qwen/Qwen3-32B", "max_model_len": 32_768}

    suggested = suggest_custom_base_model("vllm", "prod-qwen", metadata)
    assert suggested == "alibaba/qwen3-32b"

    facts = resolve_catalog_row_facts(metadata, matched_base_model=suggested)
    assert facts.max_input_tokens == 32_768
    assert facts.max_output_tokens == 16_384


def test_vllm_recognized_root_takes_precedence_over_compatibility_alias() -> None:
    metadata = {"id": "gpt-4o", "root": "Qwen/Qwen3-32B", "max_model_len": 32_768}

    suggested = suggest_custom_base_model("vllm", "gpt-4o", metadata)
    assert suggested == "alibaba/qwen3-32b"

    candidates = suggest_custom_base_model_candidates(
        "vllm", "gpt-4o", metadata, limit=5
    )
    assert candidates[0].base_model == "alibaba/qwen3-32b"
    assert all(c.base_model != "openai/gpt-4o" for c in candidates)

    facts = resolve_catalog_row_facts(metadata, matched_base_model=suggested)
    assert facts.supports_reasoning is True
    assert facts.reasoning_levels != (ReasoningLevel.OFF,)
    assert facts.max_input_tokens == 32_768
    assert facts.max_output_tokens == 16_384


def test_vllm_unrecognized_local_root_falls_back_to_served_model_name() -> None:
    metadata = {"id": "qwen3-32b", "root": "/models/v2"}

    suggested = suggest_custom_base_model("vllm", "qwen3-32b", metadata)
    assert suggested == "alibaba/qwen3-32b"


@pytest.mark.parametrize(
    ("ollama_name", "expected_base"),
    [
        ("qwen3:32b", "alibaba/qwen3-32b"),
        ("gpt-oss:120b", "openai/gpt-oss-120b"),
        ("llama3.3:70b", "meta/llama-3.3-70b-instruct"),
    ],
)
def test_ollama_tag_suggests_base_model(ollama_name: str, expected_base: str) -> None:
    assert (
        suggest_custom_base_model("ollama", ollama_name, {"id": ollama_name})
        == expected_base
    )


@pytest.mark.parametrize(
    ("provider", "model_name", "expected"),
    [
        # Variant words (chat, instruct, it) and ties must never mis-link.
        ("litellm", "gpt-5-chat", "openai/gpt-5-chat-latest"),
        ("litellm", "gpt-4o-chat", None),
        ("litellm", "gpt-3.5-turbo-instruct", None),
        ("ollama", "kimi-k2", "moonshotai/kimi-k2"),
        # One-sided sizes and bare family names stay manual suggestions.
        ("ollama", "deepseek-r1:7b", None),
        ("ollama", "deepseek-r1:70b", None),
        ("ollama", "deepseek-r1", "deepseek/deepseek-r1"),
        ("ollama", "qwen3", None),
        ("ollama", "gemma3", None),
        ("ollama", "llama3.1", None),
        ("ollama", "gpt-oss", None),
        # Distinguishing family tokens must not auto-link.
        ("ollama", "llama3:8b", None),
        ("ollama", "qwen2.5-coder:7b", None),
        ("ollama", "qwen2.5-vl:7b", None),
        # Quantization/precision tags and version separators normalize cleanly.
        ("ollama", "llama3.1:8b-instruct-q8_0", "meta/llama-3.1-8b-instruct"),
        ("ollama", "qwen2.5:7b-instruct-q4_K_M", "alibaba/qwen2.5-7b-instruct"),
        ("ollama", "gemma3:4b-it-qat", "google/gemma-3-4b-it"),
        ("vllm", "Qwen/Qwen3-8B-FP8", "alibaba/qwen3-8b"),
        ("vllm", "Qwen/Qwen3-8B-AWQ", "alibaba/qwen3-8b"),
        (
            "custom-model-provider",
            "meta-llama/Meta-Llama-3.1-70B-Instruct-AWQ",
            "meta/llama-3.1-70b-instruct",
        ),
        (
            "custom-model-provider",
            "Qwen/Qwen2.5-72B-Instruct-GPTQ-Int4",
            "alibaba/qwen2.5-72b-instruct",
        ),
        (
            "openrouter",
            "anthropic/claude-3.5-sonnet",
            "anthropic/claude-3-5-sonnet-20241022",
        ),
        ("openrouter", "google/gemini-2.0-flash-001", "google/gemini-2.0-flash"),
        ("litellm", "claude-3.5-sonnet", "anthropic/claude-3-5-sonnet-20241022"),
        ("litellm", "claude-3.5-haiku", "anthropic/claude-3-5-haiku-20241022"),
        ("litellm", "gpt-4o-mini-2024-07-18", "openai/gpt-4o-mini"),
        ("litellm", "gpt-4o-2024-08-06", "openai/gpt-4o-2024-08-06"),
    ],
)
def test_custom_auto_match_battery(
    provider: str, model_name: str, expected: str | None
) -> None:
    assert (
        suggest_custom_base_model(provider, model_name, {"id": model_name}) == expected
    )


def test_partial_variant_names_remain_manual_suggestions() -> None:
    for ollama_name in ("llama3:8b", "qwen2.5-coder:7b", "qwen2.5-vl:7b"):
        assert suggest_custom_base_model_candidates(
            "ollama", ollama_name, {"id": ollama_name}, limit=5
        )


def test_candidates_are_ranked_and_bounded() -> None:
    candidates = suggest_custom_base_model_candidates(
        "vllm", "Qwen/Qwen3-32B", {"id": "Qwen/Qwen3-32B"}, limit=5
    )

    assert len(candidates) >= 1
    assert len(candidates) <= 5
    assert candidates[0].base_model == "alibaba/qwen3-32b"


def test_openrouter_server_reported_facts_fallback() -> None:
    metadata = {
        "id": "custom-lab/unmapped-model",
        "context_length": 131_072,
        "top_provider": {"max_completion_tokens": 16_384},
        "architecture": {"input_modalities": ["text", "image"]},
        "reasoning": {"supported_efforts": ["low", "medium", "high"]},
    }

    facts = extract_server_reported_facts(metadata)
    assert facts.max_input_tokens == 131_072
    assert facts.max_output_tokens == 16_384
    assert facts.supports_vision is True
    assert facts.supports_reasoning is True
    assert facts.reasoning_levels == (
        ReasoningLevel.LOW,
        ReasoningLevel.MEDIUM,
        ReasoningLevel.HIGH,
    )


def test_vllm_server_reported_max_model_len_fallback() -> None:
    facts = extract_server_reported_facts(
        {"id": "internal/custom", "max_model_len": 98_304}
    )

    assert facts.max_input_tokens == 98_304
    assert facts.max_output_tokens is None


def test_litellm_model_info_server_reported_facts_fallback() -> None:
    metadata = {
        "id": "corporate-gateway-model",
        "model_info": {
            "max_input_tokens": 200_000,
            "max_output_tokens": 32_768,
            "supports_vision": True,
            "supports_reasoning": True,
        },
    }

    facts = extract_server_reported_facts(metadata)
    assert facts.max_input_tokens == 200_000
    assert facts.max_output_tokens == 32_768
    assert facts.supports_vision is True
    assert facts.supports_reasoning is True


def test_ollama_api_show_server_reported_facts_fallback() -> None:
    metadata = {
        "id": "local-custom:latest",
        "ollama_show": {
            "capabilities": ["completion", "tools", "thinking", "vision"],
            "model_info": {"qwen3.context_length": 65_536},
        },
    }

    facts = extract_server_reported_facts(metadata)
    assert facts.max_input_tokens == 65_536
    assert facts.supports_reasoning is True
    assert facts.supports_vision is True


def test_generic_unmapped_model_falls_back_to_empty_facts() -> None:
    facts = resolve_catalog_row_facts(
        {"id": "internal-finetune-v1"},
        matched_base_model=None,
    )

    assert facts.max_input_tokens is None
    assert facts.max_output_tokens is None
    assert facts.reasoning_levels is None
    assert facts.default_reasoning_level is None


def test_server_reported_limits_win_over_matched_base_model() -> None:
    vllm_with_limit = {
        "id": "custom/qwen3-32b",
        "max_model_len": 32_768,
    }
    linked_with_limit = resolve_catalog_row_facts(
        vllm_with_limit, matched_base_model="alibaba/qwen3-32b"
    )
    assert linked_with_limit.max_input_tokens == 32_768
    # Unreported facts (such as output limit) still come from the matched base model.
    assert linked_with_limit.max_output_tokens == 16_384

    vllm_without_limit = {"id": "custom/qwen3-32b"}
    linked_without_limit = resolve_catalog_row_facts(
        vllm_without_limit, matched_base_model="alibaba/qwen3-32b"
    )
    assert linked_without_limit.max_input_tokens == 131_072
    assert linked_without_limit.max_output_tokens == 16_384

    cleared = resolve_catalog_row_facts(vllm_with_limit, matched_base_model=None)
    assert cleared.max_input_tokens == 32_768
    assert cleared.max_output_tokens is None


@pytest.mark.anyio
async def test_enrich_discovered_litellm_models_merges_model_info(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        assert request.url.path == "/proxy/model/info"
        assert request.headers["authorization"] == "Bearer sk-litellm"
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "model_name": "corp-claude",
                        "model_info": {
                            "max_input_tokens": 200_000,
                            "max_output_tokens": 32_768,
                            "supports_vision": True,
                        },
                    }
                ]
            },
        )

    monkeypatch.setattr(
        "tracecat.agent.provider.discovery.create_outbound_http_client",
        lambda *, origin_url, timeout: httpx.AsyncClient(
            transport=httpx.MockTransport(handler), timeout=timeout
        ),
    )

    models: list[dict[str, object]] = [{"id": "corp-claude"}, {"id": "other-model"}]
    enriched = await enrich_discovered_gateway_models(
        "litellm",
        "https://litellm.example.com/proxy/v1",
        models,
        api_key="sk-litellm",
    )

    assert seen_urls == ["https://litellm.example.com/proxy/model/info"]
    assert enriched[0]["max_input_tokens"] == 200_000
    assert enriched[0]["max_output_tokens"] == 32_768
    assert enriched[0]["supports_vision"] is True
    assert "model_info" not in enriched[0]
    facts = extract_server_reported_facts(enriched[0])
    assert facts.max_input_tokens == 200_000
    assert facts.max_output_tokens == 32_768
    assert facts.supports_vision is True
    assert "max_input_tokens" not in enriched[1]


@pytest.mark.anyio
async def test_enrich_discovered_ollama_models_merges_api_show(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_bodies: list[object] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/show"
        seen_bodies.append(request.read().decode())
        return httpx.Response(
            200,
            json={
                "capabilities": ["completion", "tools", "thinking"],
                "model_info": {"qwen3.context_length": 65_536},
            },
        )

    monkeypatch.setattr(
        "tracecat.agent.provider.discovery.create_outbound_http_client",
        lambda *, origin_url, timeout: httpx.AsyncClient(
            transport=httpx.MockTransport(handler), timeout=timeout
        ),
    )

    enriched = await enrich_discovered_gateway_models(
        "ollama",
        "http://ollama.internal:11434/v1",
        [{"id": "local-qwen:32b"}],
    )

    assert len(seen_bodies) == 1
    assert '"local-qwen:32b"' in str(seen_bodies[0])
    assert enriched[0]["max_input_tokens"] == 65_536
    assert enriched[0]["supports_reasoning"] is True
    assert "ollama_show" not in enriched[0]
    facts = extract_server_reported_facts(enriched[0])
    assert facts.max_input_tokens == 65_536
    assert facts.supports_reasoning is True


@pytest.mark.anyio
async def test_enrich_discovered_gateway_models_swallows_endpoint_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "not found"})

    monkeypatch.setattr(
        "tracecat.agent.provider.discovery.create_outbound_http_client",
        lambda *, origin_url, timeout: httpx.AsyncClient(
            transport=httpx.MockTransport(handler), timeout=timeout
        ),
    )

    models: list[dict[str, object]] = [{"id": "corp-claude"}]
    enriched = await enrich_discovered_gateway_models(
        "litellm", "https://litellm.example.com/v1", models
    )
    assert enriched == [{"id": "corp-claude"}]
