"""Custom-provider models.dev matching and server-reported fact extraction."""

from decimal import Decimal

import httpx
import pytest

from tracecat.agent.catalog.custom_matching import (
    _exact_match_query,
    candidate_from_profile,
    resolve_auto_model_match,
    suggest_custom_base_model_candidates,
)
from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.reasoning import reads_anthropic_thinking
from tracecat.agent.catalog.server_facts import (
    compute_auto_model_match,
    compute_stored_auto_match,
    extract_server_reported_facts,
    resolve_catalog_model_match,
    resolve_catalog_row_facts,
)
from tracecat.agent.catalog.snapshot import (
    load_provider_matching_models,
    provider_profiles_by_base_model,
    resolve_match_target_profile,
)
from tracecat.agent.provider.discovery import enrich_discovered_gateway_models
from tracecat.agent.usage.pricing import cost_at_catalog_rates, is_priceable_rates
from tracecat.agent.usage.types import LLMUsage


def test_openrouter_slug_auto_matches_without_admin_input() -> None:
    auto = resolve_auto_model_match(
        "openrouter",
        "anthropic/claude-sonnet-4.6",
        {"id": "anthropic/claude-sonnet-4.6"},
    )
    assert auto is not None
    profile, tier = auto
    assert profile.base_model == "anthropic/claude-sonnet-4-6"
    assert profile.provider_slug == "openrouter"
    assert tier == "reference_host"

    matched_id, match_source = compute_stored_auto_match(
        "openrouter",
        "anthropic/claude-sonnet-4.6",
        {"id": "anthropic/claude-sonnet-4.6"},
    )
    assert matched_id == profile.stored_override_key
    assert match_source == "auto"

    facts = resolve_catalog_row_facts(
        {"id": "anthropic/claude-sonnet-4.6"},
        organization_id="org-1",
        model_provider="openrouter",
        model_name="anthropic/claude-sonnet-4.6",
        matched_model_id=matched_id,
        match_source=match_source,
    )
    assert facts.max_input_tokens is not None and facts.max_input_tokens >= 200_000
    assert facts.max_output_tokens is not None and facts.max_output_tokens > 0
    assert facts.price_rates is not None
    assert (
        facts.reasoning_levels is not None
        and ReasoningLevel.HIGH in facts.reasoning_levels
    )


def test_vllm_root_hf_repo_auto_matches_base_model() -> None:
    metadata = {"id": "prod-qwen", "root": "Qwen/Qwen3-32B", "max_model_len": 32_768}

    auto = resolve_auto_model_match("vllm", "prod-qwen", metadata)
    assert auto is not None
    profile, _ = auto
    assert profile.base_model == "alibaba/qwen3-32b"

    matched_id, match_source = compute_stored_auto_match("vllm", "prod-qwen", metadata)
    facts = resolve_catalog_row_facts(
        metadata,
        organization_id="org-1",
        model_provider="vllm",
        model_name="prod-qwen",
        matched_model_id=matched_id,
        match_source=match_source,
    )
    assert facts.max_input_tokens == 32_768
    assert facts.max_output_tokens == 16_384


def test_vllm_recognized_root_takes_precedence_over_compatibility_alias() -> None:
    metadata = {"id": "gpt-4o", "root": "Qwen/Qwen3-32B", "max_model_len": 32_768}

    auto = resolve_auto_model_match("vllm", "gpt-4o", metadata)
    assert auto is not None
    assert auto[0].base_model == "alibaba/qwen3-32b"

    candidates = suggest_custom_base_model_candidates(
        "vllm", "gpt-4o", metadata, limit=5
    )
    assert candidates[0].base_model == "alibaba/qwen3-32b"
    assert candidates[0].match_id == auto[0].match_id
    assert all(c.base_model != "openai/gpt-4o" for c in candidates)

    matched_id, match_source = compute_stored_auto_match("vllm", "gpt-4o", metadata)
    facts = resolve_catalog_row_facts(
        metadata,
        organization_id="org-1",
        model_provider="vllm",
        model_name="gpt-4o",
        matched_model_id=matched_id,
        match_source=match_source,
    )
    assert facts.supports_reasoning is True
    assert facts.reasoning_levels != (ReasoningLevel.OFF,)
    assert facts.max_input_tokens == 32_768
    assert facts.max_output_tokens == 16_384


def test_vllm_unrecognized_local_root_falls_back_to_served_model_name() -> None:
    metadata = {"id": "qwen3-32b", "root": "/models/v2"}

    auto = resolve_auto_model_match("vllm", "qwen3-32b", metadata)
    assert auto is not None
    assert auto[0].base_model == "alibaba/qwen3-32b"


_SUGGESTION_MATCH_BATTERY: tuple[tuple[str, str, str | None], ...] = (
    ("ollama", "qwen3:32b", "alibaba/qwen3-32b"),
    ("ollama", "llama3:8b", None),
    ("ollama", "llama3", None),
    ("ollama", "llama3:latest", None),
    ("ollama", "llama3:70b-instruct-q4_K_M", None),
    ("ollama", "llama3.1:8b-instruct-q8_0", "meta/llama-3.1-8b-instruct"),
    ("ollama", "llama3.2:3b", "meta/llama-3.2-3b"),
    ("ollama", "llama3.2-vision:11b", "meta/llama-3.2-11b-vision-instruct"),
    ("ollama", "llama3.3:70b", "meta/llama-3.3-70b-instruct"),
    ("ollama", "qwen2.5:7b", "alibaba/qwen2.5-7b-instruct"),
    ("ollama", "qwen2.5-coder:7b", None),
    ("ollama", "qwen2.5-vl:7b", None),
    ("ollama", "qwen2.5:72b-instruct-fp16", "alibaba/qwen2.5-72b-instruct"),
    ("ollama", "qwen3:8b", "alibaba/qwen3-8b"),
    ("ollama", "qwen3:30b-a3b", "alibaba/qwen3-30b-a3b"),
    ("ollama", "qwen3-coder:30b", None),
    ("ollama", "mistral", None),
    ("ollama", "mistral:7b-instruct-v0.3-q4_0", "mistral/mistral-7b-instruct-v0.3"),
    ("ollama", "mistral-nemo:12b", None),
    ("ollama", "mixtral:8x7b", None),
    ("ollama", "gemma2:9b", None),
    ("ollama", "gemma3:27b", "google/gemma-3-27b-it"),
    ("ollama", "gemma3:4b-it-qat", "google/gemma-3-4b-it"),
    ("ollama", "phi3:mini", None),
    ("ollama", "phi3:medium", None),
    ("ollama", "phi4", "microsoft/phi-4"),
    ("ollama", "phi4-mini", "microsoft/phi-4-mini"),
    ("ollama", "deepseek-r1:7b", None),
    ("ollama", "deepseek-r1:70b", None),
    ("ollama", "deepseek-r1", None),
    ("ollama", "deepseek-v3", "deepseek/deepseek-v3"),
    ("ollama", "gpt-oss:20b", "openai/gpt-oss-20b"),
    ("ollama", "gpt-oss:120b", "openai/gpt-oss-120b"),
    ("ollama", "codellama:7b", None),
    ("ollama", "llava:13b", None),
    ("ollama", "command-r", None),
    ("ollama", "granite3.3:8b", None),
    (
        "custom-model-provider",
        "meta-llama/Llama-3.1-8B-Instruct",
        "meta/llama-3.1-8b-instruct",
    ),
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
        "custom-model-provider",
        "Qwen/Qwen2.5-Coder-32B-Instruct",
        "alibaba/qwen2.5-coder-32b-instruct",
    ),
    (
        "custom-model-provider",
        "Qwen/Qwen3-235B-A22B-Instruct-2507",
        "alibaba/qwen3-235b-a22b-instruct-2507",
    ),
    ("custom-model-provider", "mistralai/Mistral-7B-Instruct-v0.2", None),
    (
        "custom-model-provider",
        "mistralai/Mistral-Small-3.1-24B-Instruct-2503",
        "mistral/mistral-small-3-1-24b-instruct-2503",
    ),
    ("custom-model-provider", "google/gemma-3-27b-it", "google/gemma-3-27b-it"),
    ("custom-model-provider", "microsoft/Phi-3.5-mini-instruct", None),
    (
        "custom-model-provider",
        "deepseek-ai/DeepSeek-R1-Distill-Qwen-32B",
        "deepseek/deepseek-r1-distill-qwen-32b",
    ),
    (
        "custom-model-provider",
        "deepseek-ai/DeepSeek-R1-Distill-Llama-70B",
        "deepseek/deepseek-r1-distill-llama-70b",
    ),
    ("custom-model-provider", "openai/gpt-oss-120b", "openai/gpt-oss-120b"),
    (
        "custom-model-provider",
        "nvidia/Llama-3.3-Nemotron-Super-49B-v1",
        "nvidia/llama-3.3-nemotron-super-49b-v1",
    ),
    ("openrouter", "openai/gpt-4o", "openai/gpt-4o"),
    ("openrouter", "openai/gpt-4o-mini", "openai/gpt-4o-mini"),
    (
        "openrouter",
        "anthropic/claude-3.5-sonnet",
        "anthropic/claude-3-5-sonnet-20241022",
    ),
    ("openrouter", "anthropic/claude-3-haiku", "anthropic/claude-3-haiku-20240307"),
    (
        "openrouter",
        "meta-llama/llama-3.1-8b-instruct:free",
        "meta/llama-3.1-8b-instruct",
    ),
    ("openrouter", "openai/gpt-3.5-turbo", "openai/gpt-3.5-turbo"),
    ("openrouter", "google/gemini-2.0-flash-001", "google/gemini-2.0-flash"),
    ("openrouter", "x-ai/grok-3-mini-beta", None),
    ("openrouter", "openai/o3-mini", "openai/o3-mini"),
    ("openrouter", "openai/gpt-4.1-nano", "openai/gpt-4.1-nano"),
    ("openrouter", "openai/gpt-4-turbo-preview", None),
    ("litellm", "gpt-4o", "openai/gpt-4o"),
    ("litellm", "gpt-4", "openai/gpt-4"),
    ("litellm", "gpt-4o-mini", "openai/gpt-4o-mini"),
    ("litellm", "gpt-4.1-mini", "openai/gpt-4.1-mini"),
    ("litellm", "gpt-4.1-nano", "openai/gpt-4.1-nano"),
    ("litellm", "gpt-4-turbo", "openai/gpt-4-turbo"),
    ("litellm", "gpt-3.5-turbo", "openai/gpt-3.5-turbo"),
    ("litellm", "gpt-4o-2024-08-06", "openai/gpt-4o-2024-08-06"),
    ("litellm", "o3-mini", "openai/o3-mini"),
    ("litellm", "o1-preview", None),
    ("litellm", "gpt-4-vision-preview", None),
    ("litellm", "claude-3-5-sonnet-20241022", "anthropic/claude-3-5-sonnet-20241022"),
    ("litellm", "claude-3-5-sonnet", "anthropic/claude-3-5-sonnet-20241022"),
    ("litellm", "claude-3-sonnet", None),
    ("litellm", "claude-3-7-sonnet-latest", "anthropic/claude-3-7-sonnet-20250219"),
    ("litellm", "claude-sonnet-4-5", "anthropic/claude-sonnet-4-5"),
    ("litellm", "claude-opus-4", None),
    (
        "litellm",
        "anthropic/claude-3-haiku-20240307",
        "anthropic/claude-3-haiku-20240307",
    ),
    ("litellm", "azure/gpt-4o-prod", None),
    ("litellm", "bedrock/anthropic.claude-3-5-sonnet-20240620-v1:0", None),
    ("litellm", "gemini/gemini-1.5-pro", None),
    ("litellm", "gemini-2.5-flash", "google/gemini-2.5-flash"),
    ("litellm", "gemini-2.5-flash-lite", "google/gemini-2.5-flash-lite"),
    ("litellm", "gemini-2.0-flash", "google/gemini-2.0-flash"),
    ("litellm", "vertex_ai/gemini-1.5-flash-002", None),
    ("litellm", "mistral-large-latest", "mistral/mistral-large-latest"),
    ("litellm", "mistral/mistral-small-latest", "mistral/mistral-small-latest"),
    ("litellm", "groq/llama-3.1-8b-instant", None),
    ("litellm", "together_ai/meta-llama/Llama-3-70b-chat-hf", None),
    ("litellm", "text-embedding-3-small", "openai/text-embedding-3-small"),
    ("litellm", "my-gpt", None),
    ("litellm", "prod-chat", None),
    ("litellm", "gpt-5", "openai/gpt-5"),
    ("litellm", "gpt-5-mini", "openai/gpt-5-mini"),
    ("litellm", "gpt-5-chat", "openai/gpt-5-chat-latest"),
    ("ollama", "qwen3", None),
    ("ollama", "gemma3", None),
    ("ollama", "llama3.1", None),
    ("ollama", "llama3.1:405b", None),
    ("ollama", "qwen2.5:0.5b", None),
    ("ollama", "qwen2.5:7b-instruct-q4_K_M", "alibaba/qwen2.5-7b-instruct"),
    ("ollama", "llama3.1:8b-instruct-q4_0", "meta/llama-3.1-8b-instruct"),
    ("ollama", "deepseek-r1:1.5b", None),
    ("ollama", "deepseek-r1:32b", None),
    ("ollama", "deepseek-r1:671b", None),
    ("ollama", "qwq", None),
    ("ollama", "deepseek-coder-v2", None),
    ("ollama", "mistral-small", None),
    ("ollama", "gpt-oss", None),
    ("litellm", "gpt-4o-mini-2024-07-18", "openai/gpt-4o-mini"),
    ("litellm", "o1-mini", None),
    ("litellm", "gpt-4-32k", None),
    ("litellm", "gpt-4o-search-preview", None),
    ("litellm", "gpt-4o-audio-preview", None),
    ("litellm", "gpt-4o-realtime-preview", None),
    ("litellm", "gemini-1.5-pro-latest", None),
    ("litellm", "gpt-4.5-preview", None),
    ("litellm", "claude-3.5-sonnet", "anthropic/claude-3-5-sonnet-20241022"),
    ("litellm", "claude-3.5-haiku", "anthropic/claude-3-5-haiku-20241022"),
    ("litellm", "gpt-5-nano", "openai/gpt-5-nano"),
    ("litellm", "gpt-5-codex", "openai/gpt-5-codex"),
    ("litellm", "o3", "openai/o3"),
    ("litellm", "o4-mini", "openai/o4-mini"),
    ("litellm", "gpt-4o-chat", None),
    ("litellm", "grok-3", None),
    ("litellm", "grok-3-mini", None),
    ("litellm", "grok-4", None),
    ("litellm", "gemini-2.5-pro-preview", "google/gemini-2.5-pro-preview"),
    ("litellm", "claude-sonnet-4", None),
    ("litellm", "chatgpt-4o-latest", None),
    ("litellm", "deepseek-chat", "deepseek/deepseek-chat"),
    ("litellm", "deepseek-reasoner", "deepseek/deepseek-reasoner"),
    ("vllm", "Qwen/Qwen3-8B-AWQ", "alibaba/qwen3-8b"),
    ("vllm", "Qwen/Qwen3-8B-FP8", "alibaba/qwen3-8b"),
    ("vllm", "meta-llama/Llama-3.1-8B", "meta/llama-3.1-8b-instruct"),
    ("vllm", "Qwen/Qwen2.5-7B", "alibaba/qwen2.5-7b-instruct"),
    ("vllm", "google/gemma-3-4b-pt", None),
    ("vllm", "Qwen/QwQ-32B", "alibaba/qwq-32b"),
    (
        "vllm",
        "mistralai/Mixtral-8x7B-Instruct-v0.1",
        "mistral/mixtral-8x7b-instruct-v0.1",
    ),
    ("ollama", "llama3:8b-instruct-q4_K_M", None),
    ("ollama", "llama4:scout", None),
    ("ollama", "llama4", None),
    ("ollama", "gemma3n:e4b", "google/gemma-3n-e4b-it"),
    ("ollama", "magistral", None),
    ("ollama", "devstral", None),
    ("ollama", "kimi-k2", "moonshotai/kimi-k2"),
    ("ollama", "glm-4.6", "zhipuai/glm-4.6"),
    ("ollama", "qwen3-vl:8b", "alibaba/qwen3-vl-8b-instruct"),
    ("ollama", "qwen3:235b", None),
    ("ollama", "gpt-oss:20b-cloud", "openai/gpt-oss-20b"),
    ("litellm", "gpt-4o-mini-tts", None),
    ("litellm", "o3-deep-research", "openai/o3-deep-research"),
    ("ollama", "llama3.1:8b-instruct-q4_K_M", "meta/llama-3.1-8b-instruct"),
    ("ollama", "llama3.1:70b-instruct-q4_K_M", "meta/llama-3.1-70b-instruct"),
    ("litellm", "gemini-2.0-flash-001", "google/gemini-2.0-flash"),
    ("vllm", "meta-llama/Llama-3.3-70B-Instruct", "meta/llama-3.3-70b-instruct"),
    ("vllm", "Qwen/Qwen2.5-32B-Instruct", None),
    ("vllm", "Qwen/Qwen3-32B", "alibaba/qwen3-32b"),
    ("vllm", "Qwen/Qwen3-32B-AWQ", "alibaba/qwen3-32b"),
    ("vllm", "google/gemma-3-12b-it", "google/gemma-3-12b-it"),
    ("vllm", "mistralai/Mistral-Nemo-Instruct-2407", None),
    ("litellm", "openai/gpt-4o", "openai/gpt-4o"),
    ("litellm", "anthropic/claude-sonnet-4-5", "anthropic/claude-sonnet-4-5"),
    (
        "litellm",
        "anthropic/claude-3-5-sonnet-20241022",
        "anthropic/claude-3-5-sonnet-20241022",
    ),
    ("litellm", "gemini/gemini-2.5-pro", "google/gemini-2.5-pro"),
    ("litellm", "openai/gpt-4.1", "openai/gpt-4.1"),
    ("litellm", "deepseek/deepseek-chat", "deepseek/deepseek-chat"),
    ("litellm", "xai/grok-3", None),
    ("litellm", "gpt-4o-2024-05-13", "openai/gpt-4o-2024-05-13"),
    ("litellm", "claude-3-5-haiku-20241022", "anthropic/claude-3-5-haiku-20241022"),
    ("litellm", "claude-3-opus-20240229", None),
    ("litellm", "claude-opus-4-1-20250805", "anthropic/claude-opus-4-1-20250805"),
    ("litellm", "gpt-4.1-2025-04-14", "openai/gpt-4.1"),
    ("litellm", "o3-2025-04-16", "openai/o3"),
    ("litellm", "gpt-5-chat-latest", "openai/gpt-5-chat-latest"),
    ("litellm", "gpt-4-0613", None),
    ("ollama", "qwen2.5-coder:32b-instruct-q8_0", "alibaba/qwen2.5-coder-32b-instruct"),
    ("ollama", "deepseek-r1:8b-llama-distill-q4_K_M", None),
    ("ollama", "llama3.2:3b-instruct-fp16", "meta/llama-3.2-3b-instruct"),
    ("ollama", "gemma3:12b-it-q4_K_M", "google/gemma-3-12b-it"),
    ("ollama", "phi4:14b-q8_0", None),
    ("ollama", "mistral-small3.1:24b", "mistral/mistral-small-3.1-24b-instruct"),
    ("ollama", "qwen3:32b-q8_0", "alibaba/qwen3-32b"),
    ("ollama", "qwen3:14b", "alibaba/qwen3-14b"),
    ("ollama", "command-r7b", None),
    ("vllm", "RedHatAI/Llama-3.3-70B-Instruct-FP8-dynamic", None),
    (
        "vllm",
        "neuralmagic/Meta-Llama-3.1-8B-Instruct-FP8",
        "meta/llama-3.1-8b-instruct",
    ),
    ("litellm", "bedrock/us.anthropic.claude-sonnet-4-20250514-v1:0", None),
    ("litellm", "vertex_ai/claude-3-5-sonnet-v2@20241022", None),
    ("litellm", "azure/gpt-4o", "openai/gpt-4o"),
    ("litellm", "gpt-4o-mini-realtime-preview", None),
    ("litellm", "o1", "openai/o1"),
    ("litellm", "o1-pro", "openai/o1-pro"),
    ("litellm", "gpt-4.1-mini-2025-04-14", "openai/gpt-4.1-mini"),
    ("litellm", "gemini-1.5-flash-8b", None),
    ("litellm", "gemini-2.0-flash-lite", "google/gemini-2.0-flash-lite"),
    ("litellm", "claude-3-haiku", "anthropic/claude-3-haiku-20240307"),
    ("litellm", "mistral-large-2411", "mistral/mistral-large-2411"),
    ("litellm", "codestral-latest", "mistral/codestral-latest"),
    ("litellm", "ministral-8b-latest", None),
    ("litellm", "llama-3.3-70b-versatile", None),
    ("litellm", "qwen-2.5-32b", None),
    ("litellm", "gpt-4-turbo-2024-04-09", "openai/gpt-4-turbo"),
    ("litellm", "gpt-3.5-turbo-instruct", None),
    ("litellm", "grok-4-fast", None),
    ("vllm", "Qwen/Qwen3-4B-Thinking-2507", None),
    ("vllm", "Qwen/Qwen3-4B-Instruct-2507", None),
    (
        "vllm",
        "Qwen/Qwen3-235B-A22B-Thinking-2507",
        "alibaba/qwen3-235b-a22b-thinking-2507",
    ),
    ("litellm", "claude-3-7-sonnet-thinking", None),
    ("litellm", "gemini-2.5-flash-thinking", None),
    ("litellm", "o3-mini-high", None),
    ("litellm", "deepseek-v3.1", "deepseek/deepseek-v3.1"),
    ("litellm", "kimi-k2-thinking", "moonshotai/kimi-k2-thinking"),
    ("ollama", "magistral:24b", None),
    ("litellm", "gpt-4o-mini-search-preview", None),
    ("litellm", "qwen3-coder", None),
    ("ollama", "qwen3-coder:480b", None),
    ("litellm", "deepseek-r1-0528", "deepseek/deepseek-r1-0528"),
    ("ollama", "deepseek-r1:8b", None),
    ("litellm", "gpt-oss-120b", "openai/gpt-oss-120b"),
    ("ollama", "llama3.2:1b", "meta/llama-3.2-1b"),
    ("ollama", "llama3.2", None),
    ("ollama", "llama3.2:latest", None),
    ("vllm", "meta-llama/Llama-3.2-3B", "meta/llama-3.2-3b"),
    ("vllm", "meta-llama/Llama-3.2-3B-Instruct", "meta/llama-3.2-3b-instruct"),
    ("litellm", "gemini-2.5-flash-preview", None),
    ("litellm", "mistral-medium", "mistral/mistral-medium-latest"),
    ("litellm", "mistral-small", "mistral/mistral-small-latest"),
    ("litellm", "codestral", "mistral/codestral-latest"),
    ("ollama", "qwen3:4b", None),
    ("ollama", "qwen3:0.6b", None),
    ("ollama", "gemma3:1b", None),
    ("ollama", "gemma3:270m", None),
    (
        "vllm",
        "Qwen/Qwen3-30B-A3B-Instruct-2507-FP8",
        "alibaba/qwen3-30b-a3b-instruct-2507",
    ),
    ("vllm", "Qwen/Qwen3-30B-A3B", "alibaba/qwen3-30b-a3b"),
    ("litellm", "gpt-4-turbo-preview", None),
    ("litellm", "nova-pro", "amazon/nova-pro"),
    ("litellm", "command-r-plus", None),
    ("litellm", "claude-instant-1", None),
    ("litellm", "glm-4.5-air", "zhipuai/glm-4.5-air"),
    ("litellm", "glm-4.5", "zhipuai/glm-4.5"),
    ("ollama", "glm-4.5-air", "zhipuai/glm-4.5-air"),
    ("litellm", "phi-4-reasoning", "microsoft/phi-4-reasoning"),
    ("ollama", "phi4-reasoning", "microsoft/phi-4-reasoning"),
    ("ollama", "phi4-mini-reasoning", "microsoft/phi-4-mini-reasoning"),
    ("litellm", "deepseek/deepseek-r1", "deepseek/deepseek-r1"),
    ("openrouter", "deepseek/deepseek-r1:free", "deepseek/deepseek-r1"),
    ("openrouter", "openai/gpt-5-chat", "openai/gpt-5-chat-latest"),
    ("litellm", "ft:gpt-4o-mini:org::abc", None),
    ("litellm", "gpt-4o-mini-transcribe", None),
    ("litellm", "gpt-image-1", None),
    ("litellm", "o1-mini-2024-09-12", None),
    ("litellm", "claude-sonnet-4-20250514", "anthropic/claude-sonnet-4-20250514"),
    ("litellm", "anthropic.claude-sonnet-4-20250514-v1:0", None),
    ("litellm", "us.anthropic.claude-sonnet-4-5-20250929-v1:0", None),
)


@pytest.mark.parametrize(
    ("provider", "model_name", "expected"),
    _SUGGESTION_MATCH_BATTERY,
)
def test_custom_model_suggestion_battery(
    provider: str, model_name: str, expected: str | None
) -> None:
    assert _exact_match_query(provider, model_name) == expected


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
    assert candidates[0].match_id != ""
    assert candidates[0].provider_slug is not None
    auto = resolve_auto_model_match("vllm", "Qwen/Qwen3-32B", {"id": "Qwen/Qwen3-32B"})
    assert auto is not None
    assert auto[0].match_id == candidates[0].match_id


def test_first_party_base_models_inferred_and_ranked_above_resellers() -> None:
    by_base = provider_profiles_by_base_model()
    for base_id, expected_slug in (
        ("anthropic/claude-opus-4-6", "anthropic"),
        ("anthropic/claude-haiku-4-5-20251001", "anthropic"),
        ("openai/gpt-5.4", "openai"),
        ("google/gemini-2.5-pro", "google"),
    ):
        entries = by_base.get(base_id, ())
        assert any(p.provider_slug == expected_slug for p in entries), (
            f"Expected first-party {expected_slug} entry for {base_id}"
        )

    # Picker search and auto-match both rank origin lab above OpenRouter and arbitrary resellers.
    search_hits = suggest_custom_base_model_candidates(
        "litellm",
        "claude-opus-4-6",
        {},
        query="claude-opus-4-6",
        limit=10,
    )
    assert search_hits
    assert search_hits[0].provider_slug == "anthropic"

    dated = resolve_auto_model_match("litellm", "claude-haiku-4-5-20251001", {})
    assert dated is not None
    assert dated[0].provider_slug == "anthropic"
    assert dated[1] == "origin_lab"


def test_top_suggestion_and_provider_search_query() -> None:
    auto = resolve_auto_model_match(
        "openrouter",
        "anthropic/claude-sonnet-4.6",
        {"id": "anthropic/claude-sonnet-4.6"},
    )
    assert auto is not None
    assert auto[0].base_model == "anthropic/claude-sonnet-4-6"
    assert auto[0].provider_slug == "openrouter"
    assert auto[0].price is not None

    bedrock_hits = suggest_custom_base_model_candidates(
        "custom-model-provider",
        "unrecognized-internal-alias",
        {"id": "unrecognized-internal-alias"},
        query="amazon-bedrock gpt-5.4",
        limit=10,
    )
    assert any(c.match_id == "amazon-bedrock:openai.gpt-5.4" for c in bedrock_hits)

    # Ambiguous / unsized names stay unmatched by auto-match.
    assert resolve_auto_model_match("ollama", "llama3:8b", {"id": "llama3:8b"}) is None
    assert resolve_auto_model_match("ollama", "qwen3", {"id": "qwen3"}) is None


@pytest.mark.parametrize(
    ("provider", "model_name", "metadata", "expected_tier", "expected_slug"),
    [
        # Cloud exact tier (Bedrock, Vertex, Azure exact entries)
        pytest.param(
            "bedrock",
            "eu-sonnet",
            {"inference_profile_id": "eu.anthropic.claude-sonnet-4-6"},
            "cloud_exact",
            "amazon-bedrock",
            id="bedrock-regional-exact",
        ),
        pytest.param(
            "vertex_ai",
            "vertex-claude",
            {"vertex_model": "claude-sonnet-4-6@default"},
            "cloud_exact",
            "google-vertex",
            id="vertex-claude-exact",
        ),
        pytest.param(
            "azure_openai",
            "prod-gpt54",
            {"deployment_name": "gpt-5.4"},
            "cloud_exact",
            "azure",
            id="azure-openai-exact",
        ),
        # Origin lab tier: direct, reasoning suffix (-high), -cf suffix, dated ID, Azure misses, embeddings
        pytest.param(
            "litellm",
            "claude-opus-4-6",
            {},
            "origin_lab",
            "anthropic",
            id="litellm-origin-lab",
        ),
        pytest.param(
            "litellm",
            "claude-sonnet-4-6-high",
            {},
            "origin_lab",
            "anthropic",
            id="reasoning-suffix-high",
        ),
        pytest.param(
            "litellm",
            "gpt-5.4-high",
            {},
            "origin_lab",
            "openai",
            id="openai-reasoning-suffix-high",
        ),
        pytest.param(
            "litellm",
            "claude-opus-4-6-cf",
            {},
            "origin_lab",
            "anthropic",
            id="cf-suffix",
        ),
        pytest.param(
            "litellm",
            "claude-haiku-4-5-20251001",
            {},
            "origin_lab",
            "anthropic",
            id="dated-id-origin-lab",
        ),
        pytest.param(
            "azure_ai",
            "claude-haiku-4-5-20251001",
            {"azure_ai_model_name": "claude-haiku-4-5-20251001"},
            "origin_lab",
            "anthropic",
            id="azure-ai-claude-origin-lab",
        ),
        pytest.param(
            "azure_openai",
            "my-friendly-alias",
            {"deployment_name": "gpt-5.4-prod"},
            "reference_host",
            "azure",
            id="azure-deployment-name-fallback",
        ),
        pytest.param(
            "litellm",
            "cohere/embed-v4.0",
            {"mode": "embedding"},
            "origin_lab",
            "cohere",
            id="cohere-embedding-origin-lab",
        ),
        pytest.param(
            "litellm",
            "text-embedding-3-small",
            {"mode": "embedding"},
            "origin_lab",
            "openai",
            id="openai-embedding-origin-lab",
        ),
        # Reference host tier: vendor prefix (nvidia/) and open-weight models without priced origin lab
        pytest.param(
            "litellm",
            "nvidia/llama-3.3-70b-instruct",
            {},
            "reference_host",
            "openrouter",
            id="vendor-prefix-nvidia-reference-host",
        ),
        pytest.param(
            "openrouter",
            "anthropic/claude-opus-4-6",
            {},
            "reference_host",
            "openrouter",
            id="openrouter-exact-provider",
        ),
        # Azure OpenAI falls back to model_name when deployment_name does not resolve.
        pytest.param(
            "azure_openai",
            "gpt-4o",
            {"deployment_name": "unmapped-custom-deployment"},
            "cloud_exact",
            "azure",
            id="azure-deployment-miss-falls-back-to-model-name",
        ),
        # Unmatched tier: internal aliases, unmapped Azure deployments+names, unsized Ollama
        pytest.param(
            "litellm",
            "my-internal-finetune",
            {},
            "unmatched",
            None,
            id="unrecognized-custom-alias",
        ),
        pytest.param(
            "azure_openai",
            "custom-internal-name",
            {"deployment_name": "unmapped-custom-deployment"},
            "unmatched",
            None,
            id="unmapped-azure-deployment-and-name-unmatched",
        ),
        pytest.param(
            "ollama",
            "qwen3",
            {},
            "unmatched",
            None,
            id="ollama-unsized-unmatched",
        ),
    ],
)
def test_resolution_chain_synthetic_name_shapes_and_tiers(
    provider: str,
    model_name: str,
    metadata: dict[str, object],
    expected_tier: str,
    expected_slug: str | None,
) -> None:
    resolution = compute_auto_model_match(
        metadata,
        model_provider=provider,
        model_name=model_name,
    )
    assert resolution.tier == expected_tier
    if expected_slug is None:
        assert resolution.profile is None
        assert resolution.source == "none"
    else:
        assert resolution.profile is not None
        assert resolution.source == "auto"
        assert resolution.profile.provider_slug == expected_slug


def test_auto_match_never_picks_arbitrary_reseller() -> None:
    # A model served only by Tier 3 resellers (no origin lab or reference host) stays unmatched.
    resolution = compute_auto_model_match(
        {},
        model_provider="litellm",
        model_name="deepseek-v4-flash",
    )
    if resolution.profile is not None:
        assert resolution.profile.provider_slug in {
            "deepseek",
            "openrouter",
            "amazon-bedrock",
            "google-vertex",
            "google-vertex-anthropic",
            "azure",
        }


def test_stable_override_key_survives_provider_model_id_churn_and_leaves_broken_override_unpriced() -> (
    None
):
    profile = resolve_match_target_profile("anthropic:claude-opus-4-6")
    assert profile is not None
    assert (
        profile.stored_override_key
        == "anthropic|anthropic/claude-opus-4-6|claude-opus-4-6"
    )

    # Exact stored key resolves directly.
    exact = resolve_match_target_profile(profile.stored_override_key)
    assert exact == profile

    # If the provider renames its model ID in a later snapshot, (provider_slug, base_model)
    # still resolves cleanly on the same provider.
    churned = resolve_match_target_profile(
        "anthropic|anthropic/claude-opus-4-6|claude-opus-4-6-old-renamed-id"
    )
    assert churned is not None
    assert churned.provider_slug == "anthropic"
    assert churned.base_model == "anthropic/claude-opus-4-6"

    # Option B: when a user override target disappears from the snapshot, keep the row
    # unpriced (no read-time auto-match) and flag override_unavailable=True.
    dropped_user = resolve_catalog_model_match(
        organization_id="org-1",
        model_provider="litellm",
        model_name="claude-opus-4-6",
        matched_model_id="retired-provider|anthropic/claude-opus-4-6|gone-id",
        match_source="user",
    )
    assert dropped_user.override_unavailable is True
    assert dropped_user.source == "user"
    assert dropped_user.tier == "unmatched"
    assert dropped_user.profile is None

    # A stale stored auto-match waits for startup/refresh sync and does not auto-match on read.
    dropped_auto = resolve_catalog_model_match(
        organization_id="org-1",
        model_provider="litellm",
        model_name="claude-opus-4-6",
        matched_model_id="retired-provider|anthropic/claude-opus-4-6|gone-id",
        match_source="auto",
    )
    assert dropped_auto.override_unavailable is False
    assert dropped_auto.source == "none"
    assert dropped_auto.profile is None

    # Unmatched (None, None) never auto-matches on read.
    unmatched_read = resolve_catalog_model_match(
        organization_id="org-1",
        model_provider="litellm",
        model_name="claude-opus-4-6",
        matched_model_id=None,
        match_source=None,
    )
    assert unmatched_read.profile is None
    assert unmatched_read.source == "none"


def test_resolve_catalog_row_facts_uses_stored_match_overrides_clears_and_embedding_pricing() -> (
    None
):
    # Stored auto-match applies origin-lab pricing immediately while server limit wins.
    matched_id, match_source = compute_stored_auto_match("vllm", "gpt-5.4", {})
    assert match_source == "auto"
    auto_facts = resolve_catalog_row_facts(
        {
            "id": "gpt-5.4",
            "max_model_len": 100_000,
            "input_cost_per_token": 0.5,
            "output_cost_per_token": 0.5,
        },
        organization_id="org-1",
        model_provider="vllm",
        model_name="gpt-5.4",
        matched_model_id=matched_id,
        match_source=match_source,
    )
    openai_profile = resolve_match_target_profile("openai:gpt-5.4")
    assert openai_profile is not None and openai_profile.price is not None
    assert auto_facts.price_rates == dict(openai_profile.price)
    assert auto_facts.max_input_tokens == 100_000

    # User-cleared row ("no price") stays unpriced even when server metadata includes rate keys.
    cleared_facts = resolve_catalog_row_facts(
        {
            "id": "gpt-5.4",
            "max_model_len": 100_000,
            "input_cost_per_token": 0.5,
            "output_cost_per_token": 0.5,
        },
        organization_id="org-1",
        model_provider="vllm",
        model_name="gpt-5.4",
        matched_model_id=None,
        match_source="user",
    )
    assert cleared_facts.price_rates is None
    assert cleared_facts.max_input_tokens == 100_000

    # Unmatched row with no stored match is unpriced even when server metadata has rate keys.
    unmatched = resolve_catalog_row_facts(
        {
            "id": "internal-finetune-v1",
            "max_model_len": 100_000,
            "input_cost_per_token": 0.5,
            "output_cost_per_token": 0.5,
        },
        organization_id="org-1",
        model_provider="vllm",
        model_name="internal-finetune-v1",
    )
    assert unmatched.price_rates is None
    assert unmatched.max_input_tokens == 100_000

    # A vanished user override leaves no price or target model (never auto-matches on read).
    vanished = resolve_catalog_row_facts(
        {"id": "claude-opus-4-6", "input_cost_per_token": 0.5},
        organization_id="org-1",
        model_provider="vllm",
        model_name="claude-opus-4-6",
        matched_model_id="gone:model",
        match_source="user",
    )
    assert vanished.price_rates is None
    assert vanished.target_model_name is None

    # Embedding entries with input-only rates are priceable and compute non-null USD cost.
    emb_matched_id, emb_source = compute_stored_auto_match(
        "litellm", "text-embedding-3-small", {"mode": "embedding"}
    )
    assert emb_matched_id is not None and emb_source == "auto"
    emb_profile = resolve_match_target_profile(emb_matched_id)
    assert emb_profile is not None and emb_profile.facts.type == "embedding"
    assert emb_profile.price is not None
    assert is_priceable_rates(emb_profile.price, model_type="embedding") is True
    assert is_priceable_rates(emb_profile.price, model_type="chat") is False
    emb_candidate = candidate_from_profile(emb_profile)
    assert emb_candidate.input_cost_per_token is not None
    assert emb_candidate.output_cost_per_token is None
    emb_facts = resolve_catalog_row_facts(
        {"mode": "embedding"},
        organization_id="org-1",
        model_provider="litellm",
        model_name="text-embedding-3-small",
        matched_model_id=emb_matched_id,
        match_source=emb_source,
    )
    assert emb_facts.price_rates is not None
    emb_cost = cost_at_catalog_rates(
        LLMUsage(input_tokens=1_000_000, output_tokens=0), emb_facts.price_rates
    )
    assert emb_cost is not None and emb_cost > 0

    # Provider-specific overrides carry distinct provider rates and long-context tiers.
    bedrock_profile = resolve_match_target_profile("amazon-bedrock:openai.gpt-5.4")
    assert bedrock_profile is not None and bedrock_profile.price is not None

    bedrock_facts = resolve_catalog_row_facts(
        {"id": "corp-gpt54", "max_model_len": 100_000},
        organization_id="org-1",
        model_provider="custom-model-provider",
        model_name="corp-gpt54",
        matched_model_id="amazon-bedrock:openai.gpt-5.4",
        match_source="user",
    )
    assert bedrock_facts.price_rates == dict(bedrock_profile.price)
    assert bedrock_facts.max_input_tokens == 100_000

    # Platform rows price from validated metadata rates; unmatched cloud rows stay unpriced.
    platform_facts = resolve_catalog_row_facts(
        {"input_cost_per_token": 1e-6, "output_cost_per_token": 2e-6},
        organization_id=None,
        model_provider="openai",
        model_name="gpt-5.4",
    )
    assert platform_facts.price_rates == {
        "input_cost_per_token": 1e-6,
        "output_cost_per_token": 2e-6,
    }
    unmatched_cloud = resolve_catalog_row_facts(
        {"input_cost_per_token": 1e-6, "output_cost_per_token": 2e-6},
        organization_id="org-1",
        model_provider="bedrock",
        model_name="unrecognized-cloud-model",
    )
    assert unmatched_cloud.price_rates is None


def test_claude_detection_uses_matched_profile_base_model() -> None:
    # Reseller entry whose model ID does not say "claude" but whose base model is Claude.
    duo_facts = resolve_catalog_row_facts(
        {"id": "corp-duo"},
        organization_id="org-1",
        model_provider="custom-model-provider",
        matched_model_id="gitlab:duo-chat-sonnet-4-6",
    )
    assert duo_facts.target_model_name == "anthropic/claude-sonnet-4-6"
    assert reads_anthropic_thinking(
        model_provider="custom-model-provider",
        model_name=duo_facts.target_model_name or "corp-duo",
    )

    # Non-Claude match or vanished match containing "claude" is not treated as Claude.
    non_claude = resolve_catalog_row_facts(
        {"id": "corp-alias"},
        organization_id="org-1",
        model_provider="custom-model-provider",
        matched_model_id="amazon-bedrock:qwen.qwen3-32b-v1:0",
    )
    assert non_claude.target_model_name == "alibaba/qwen3-32b"
    assert not reads_anthropic_thinking(
        model_provider="custom-model-provider",
        model_name=non_claude.target_model_name or "corp-alias",
    )

    vanished_claude_slug = resolve_catalog_row_facts(
        {"id": "corp-alias"},
        organization_id="org-1",
        model_provider="custom-model-provider",
        matched_model_id="anthropic-proxy:not-a-real-model",
    )
    assert vanished_claude_slug.target_model_name is None
    assert not reads_anthropic_thinking(
        model_provider="custom-model-provider",
        model_name=vanished_claude_slug.target_model_name or "corp-alias",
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


def test_unpriceable_multi_threshold_entry_shows_no_price_and_resolves_no_rates() -> (
    None
):
    profile = resolve_match_target_profile("302ai:qwen3-max-2025-09-23")
    assert profile is not None
    candidate = candidate_from_profile(profile, score=1.0)
    assert candidate.input_cost_per_token is None
    assert candidate.output_cost_per_token is None
    assert candidate.has_long_context_pricing is False

    facts = resolve_catalog_row_facts(
        {"id": "qwen3-max"},
        organization_id="org-1",
        model_provider="custom-model-provider",
        matched_model_id=profile.match_id,
    )
    assert facts.price_rates is None


def test_separate_reasoning_token_rate_prices_reasoning_tokens_at_own_rate() -> None:
    profile = resolve_match_target_profile("alibaba:qwen-plus")
    assert profile is not None
    assert profile.price is not None
    assert "output_cost_per_reasoning_token" in profile.price
    assert is_priceable_rates(profile.price, model_type=profile.facts.type) is True

    facts = resolve_catalog_row_facts(
        {"id": "qwen-plus"},
        organization_id="org-1",
        model_provider="custom-model-provider",
        matched_model_id=profile.stored_override_key,
        match_source="user",
    )
    assert facts.price_rates == dict(profile.price)

    # 1. Reasoning tokens priced at output_cost_per_reasoning_token ($4/1M),
    #    ordinary output tokens at output_cost_per_token ($1.20/1M).
    split_cost = cost_at_catalog_rates(
        LLMUsage(input_tokens=1_000, output_tokens=500, reasoning_tokens=300),
        facts.price_rates,
    )
    assert split_cost == (
        1_000 * Decimal("4e-7") + 200 * Decimal("1.2e-6") + 300 * Decimal("4e-6")
    )

    # 2. Long-context tier (>256k) applies tier reasoning rate ($12/1M) and tier output rate ($3.60/1M).
    long_split_cost = cost_at_catalog_rates(
        LLMUsage(input_tokens=300_000, output_tokens=500, reasoning_tokens=300),
        facts.price_rates,
    )
    assert long_split_cost == (
        300_000 * Decimal("1.2e-6") + 200 * Decimal("3.6e-6") + 300 * Decimal("1.2e-5")
    )

    # 3. No reasoning split reported falls back to output rate for all output tokens.
    no_split_cost = cost_at_catalog_rates(
        LLMUsage(input_tokens=1_000, output_tokens=500),
        facts.price_rates,
    )
    assert no_split_cost == 1_000 * Decimal("4e-7") + 500 * Decimal("1.2e-6")

    # 4. reasoning_tokens > output_tokens is clamped to output_tokens.
    clamped_cost = cost_at_catalog_rates(
        LLMUsage(input_tokens=1_000, output_tokens=500, reasoning_tokens=900),
        facts.price_rates,
    )
    assert clamped_cost == 1_000 * Decimal("4e-7") + 500 * Decimal("4e-6")

    # 5. Entry without a separate reasoning rate is unchanged regardless of reasoning_tokens.
    gpt_profile = resolve_match_target_profile("openai:gpt-5.4")
    assert gpt_profile is not None and gpt_profile.price is not None
    assert "output_cost_per_reasoning_token" not in gpt_profile.price
    assert cost_at_catalog_rates(
        LLMUsage(input_tokens=300_000, output_tokens=500, reasoning_tokens=300),
        gpt_profile.price,
    ) == cost_at_catalog_rates(
        LLMUsage(input_tokens=300_000, output_tokens=500, reasoning_tokens=0),
        gpt_profile.price,
    )

    # 6. Multi-threshold reasoning entry (alibaba-cn:qwen-plus, 128k + 256k) remains unpriced.
    cn_profile = resolve_match_target_profile("alibaba-cn:qwen-plus")
    assert cn_profile is not None
    cn_facts = resolve_catalog_row_facts(
        {"id": "qwen-plus-cn"},
        organization_id="org-1",
        model_provider="custom-model-provider",
        matched_model_id=cn_profile.stored_override_key,
        match_source="user",
    )
    assert cn_facts.price_rates is None


@pytest.mark.parametrize(
    "match_id",
    [
        pytest.param("tokenharbor:deepseek-v4-flash", id="schedule"),
        pytest.param("qiniu-ai:qwen3-32b", id="thinking-rates"),
        pytest.param("decisionmodels:s1-vision", id="input-image-rates"),
    ],
)
def test_conditional_price_entries_are_left_unpriced(match_id: str) -> None:
    profile = resolve_match_target_profile(match_id)
    assert profile is not None
    assert profile.price is None

    candidate = candidate_from_profile(profile)
    assert candidate.input_cost_per_token is None
    assert candidate.output_cost_per_token is None
    assert candidate.has_long_context_pricing is False

    facts = resolve_catalog_row_facts(
        {"id": "alias"},
        organization_id="org-1",
        model_provider="custom-model-provider",
        matched_model_id=profile.match_id,
    )
    assert facts.price_rates is None
    if profile.facts.type in {"chat", "embedding"}:
        assert facts.max_input_tokens is not None


def test_embedding_and_chat_modalities_are_isolated() -> None:
    # An embedding row auto-matches and searches bundled embedding entries only.
    auto_emb = resolve_auto_model_match(
        "vllm",
        "Qwen/Qwen3-Embedding-8B",
        {"id": "Qwen/Qwen3-Embedding-8B", "mode": "embedding"},
    )
    assert auto_emb is not None
    assert auto_emb[0].base_model == "alibaba/qwen3-embedding-8b"
    assert auto_emb[0].facts.type == "embedding"

    embedding_search = suggest_custom_base_model_candidates(
        "vllm",
        "my-embedder",
        {"mode": "embedding"},
        query="qwen3",
        limit=10,
    )
    assert embedding_search
    for cand in embedding_search:
        prof = resolve_match_target_profile(cand.match_id)
        assert prof is not None and prof.facts.type == "embedding"

    # A chat row searches chat entries only (never embeddings or images).
    chat_search = suggest_custom_base_model_candidates(
        "vllm",
        "my-chat-model",
        {},
        query="qwen3",
        limit=10,
    )
    assert chat_search
    for cand in chat_search:
        prof = resolve_match_target_profile(cand.match_id)
        assert prof is not None and prof.facts.type == "chat"

    assert (
        suggest_custom_base_model_candidates(
            "vllm",
            "my-chat-model",
            {},
            query="text-embedding-3-small",
            limit=10,
        )
        == []
    )

    image_search = suggest_custom_base_model_candidates(
        "vllm",
        "my-chat-model",
        {},
        query="gemini-2.5-flash-image",
        limit=10,
    )
    assert image_search == []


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
                "supports_reasoning": True,
                "reasoning_levels": (
                    ReasoningLevel.LOW,
                    ReasoningLevel.MEDIUM,
                    ReasoningLevel.HIGH,
                ),
            },
            id="openrouter-raw-fallback",
        ),
        pytest.param(
            {"id": "internal/custom", "max_model_len": 98_304},
            {"max_input_tokens": 98_304, "max_output_tokens": None},
            id="vllm-max-model-len-fallback",
        ),
        pytest.param(
            {
                "id": "corporate-gateway-model",
                "max_input_tokens": 200_000,
                "max_output_tokens": 32_768,
                "supports_vision": True,
                "supports_reasoning": True,
            },
            {
                "max_input_tokens": 200_000,
                "max_output_tokens": 32_768,
                "supports_vision": True,
                "supports_reasoning": True,
            },
            id="standard-decoded-facts",
        ),
        pytest.param(
            {"id": "internal-finetune-v1"},
            {
                "max_input_tokens": None,
                "max_output_tokens": None,
                "reasoning_levels": None,
                "default_reasoning_level": None,
            },
            id="unmapped-empty-facts",
        ),
    ],
)
def test_server_reported_facts_extraction(
    metadata: dict[str, object], expected: dict[str, object]
) -> None:
    facts = extract_server_reported_facts(metadata)
    for field, value in expected.items():
        assert getattr(facts, field) == value


def test_server_reported_limits_win_over_matched_base_model() -> None:
    vllm_with_limit = {
        "id": "custom/qwen3-32b",
        "max_model_len": 32_768,
    }
    linked_with_limit = resolve_catalog_row_facts(
        vllm_with_limit,
        organization_id="org-1",
        model_provider="vllm",
        matched_model_id="alibaba/qwen3-32b",
    )
    assert linked_with_limit.max_input_tokens == 32_768
    # Unreported facts (such as output limit) still come from the matched base model.
    assert linked_with_limit.max_output_tokens == 16_384

    vllm_without_limit = {"id": "custom/qwen3-32b"}
    linked_without_limit = resolve_catalog_row_facts(
        vllm_without_limit,
        organization_id="org-1",
        model_provider="vllm",
        matched_model_id="alibaba/qwen3-32b",
    )
    assert linked_without_limit.max_input_tokens == 131_072
    assert linked_without_limit.max_output_tokens == 16_384

    cleared = resolve_catalog_row_facts(
        vllm_with_limit,
        organization_id="org-1",
        model_provider="vllm",
        matched_model_id=None,
        match_source="user",
    )
    assert cleared.max_input_tokens == 32_768
    assert cleared.max_output_tokens is None


def test_server_reported_wins_for_limits_only_and_base_model_wins_for_capabilities_and_reasoning() -> (
    None
):
    from tracecat.agent.catalog.server_facts import (
        decode_discovered_model_metadata,
        decode_litellm_facts,
    )
    from tracecat.agent.catalog.snapshot import catalog_facts_to_metadata

    # OpenRouter reports one reasoning effort and text-only vision, plus bad/non-positive limits;
    # matched openai/gpt-5 supplies full reasoning levels, vision flag, and fallback limits.
    openrouter_raw = {
        "id": "openai/gpt-5",
        "context_length": "400000",
        "top_provider": {"context_length": 0, "max_completion_tokens": -5},
        "reasoning": {"supported_efforts": ["high"]},
        "architecture": {"input_modalities": ["text"]},
    }
    openrouter_meta = decode_discovered_model_metadata(openrouter_raw)
    openrouter_facts = resolve_catalog_row_facts(
        openrouter_meta,
        organization_id="org-1",
        model_provider="openrouter",
        matched_model_id="openai/gpt-5",
    )
    assert openrouter_facts.reasoning_levels is not None
    assert len(openrouter_facts.reasoning_levels) >= 4
    assert ReasoningLevel.MINIMAL in openrouter_facts.reasoning_levels
    assert openrouter_facts.supports_vision is True
    assert openrouter_facts.max_input_tokens is not None

    # LiteLLM reports a lower max_input_tokens and False capability flags;
    # server limit wins (8,000) while matched base model keeps its reasoning/vision capabilities.
    litellm_meta = {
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
    litellm_facts = resolve_catalog_row_facts(
        litellm_meta,
        organization_id="org-1",
        model_provider="litellm",
        matched_model_id="openai/gpt-5",
    )
    assert litellm_facts.max_input_tokens == 8_000
    assert litellm_facts.supports_reasoning is True
    assert litellm_facts.supports_vision is True
    assert litellm_facts.reasoning_levels is not None
    assert len(litellm_facts.reasoning_levels) >= 4

    # When cleared (or without a match), server-reported capability flags apply directly.
    unmatched = resolve_catalog_row_facts(
        litellm_meta,
        organization_id="org-1",
        model_provider="litellm",
        matched_model_id=None,
        match_source="user",
    )
    assert unmatched.max_input_tokens == 8_000
    assert unmatched.supports_reasoning is False
    assert unmatched.supports_vision is False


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
    result = await enrich_discovered_gateway_models(
        "litellm",
        "https://litellm.example.com/proxy/v1",
        models,
        api_key="sk-litellm",
    )

    assert seen_urls == ["https://litellm.example.com/proxy/model/info"]
    assert result.failed_model_ids == frozenset()
    assert result.models[0]["max_input_tokens"] == 200_000
    assert result.models[0]["max_output_tokens"] == 32_768
    assert result.models[0]["supports_vision"] is True
    assert "model_info" not in result.models[0]
    facts = extract_server_reported_facts(result.models[0])
    assert facts.max_input_tokens == 200_000
    assert facts.max_output_tokens == 32_768
    assert facts.supports_vision is True
    assert "max_input_tokens" not in result.models[1]


@pytest.mark.anyio
async def test_enrich_discovered_ollama_models_merges_api_show(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_bodies: list[object] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/show"
        body = request.read().decode()
        seen_bodies.append(body)
        if "plain-llama" in body:
            return httpx.Response(
                200,
                json={
                    "capabilities": ["completion"],
                    "model_info": {"llama.context_length": 32_768},
                },
            )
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

    result = await enrich_discovered_gateway_models(
        "ollama",
        "http://ollama.internal:11434/v1",
        [{"id": "local-qwen:32b"}, {"id": "plain-llama:8b"}],
    )

    assert len(seen_bodies) == 2
    assert result.failed_model_ids == frozenset()
    assert result.models[0]["max_input_tokens"] == 65_536
    assert result.models[0]["supports_reasoning"] is True
    assert result.models[0]["supports_vision"] is False
    assert "ollama_show" not in result.models[0]
    facts = extract_server_reported_facts(result.models[0])
    assert facts.max_input_tokens == 65_536
    assert facts.supports_reasoning is True
    assert facts.supports_vision is False

    # Ollama models whose capabilities omit thinking/vision explicitly record False
    # and emit off-only reasoning levels so non-thinking models never receive think=True.
    plain_facts = extract_server_reported_facts(result.models[1])
    assert plain_facts.max_input_tokens == 32_768
    assert plain_facts.supports_reasoning is False
    assert plain_facts.supports_vision is False
    assert plain_facts.reasoning_levels == (ReasoningLevel.OFF,)

    from tracecat.agent.catalog.server_facts import decode_ollama_facts
    from tracecat.agent.gateway_reasoning import (
        send_reasoning_level_as_provider_parameter,
    )

    # Gateway omits ``think`` when Ollama discovery reported no thinking capability.
    request_data: dict[str, object] = {"reasoning_effort": "high"}
    send_reasoning_level_as_provider_parameter(
        request_data,
        "ollama/llama3:8b",
        model_facts=plain_facts,
    )
    assert "think" not in request_data
    assert "reasoning_effort" not in request_data

    # Genuinely unknown capabilities (no ``capabilities`` list) keep reasoning_levels=None.
    unknown_facts = decode_ollama_facts({"model_info": {"llama.context_length": 8192}})
    assert unknown_facts.max_input_tokens == 8192
    assert unknown_facts.supports_reasoning is None
    assert unknown_facts.reasoning_levels is None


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
    result = await enrich_discovered_gateway_models(
        "litellm", "https://litellm.example.com/v1", models
    )
    assert result.models == [{"id": "corp-claude"}]
    assert result.failed_model_ids == frozenset({"corp-claude"})
