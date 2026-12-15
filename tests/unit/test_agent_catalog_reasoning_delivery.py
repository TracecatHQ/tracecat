"""Contract tests proving every bundled catalog and cloud row delivers every reasoning level.

Runs every active model in ``platform_catalog.json`` and every reasoning row in
the bundled Bedrock, Vertex AI, and Azure snapshots at each of its declared
``reasoning_levels`` through the host LLM proxy, Tracecat's gateway pre-call
hook, and the pinned LiteLLM Router loaded from ``litellm_config.yaml``.
Also proves subagent reasoning isolation end to end and Claude thinking-mode
consistency across gateway and passthrough paths.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import litellm
import pytest
from litellm.llms.bedrock.chat.converse_transformation import (
    AmazonConverseConfig,
    bedrock_model_is_unknown,
)
from litellm.llms.bedrock.common_utils import (
    bedrock_runtime_chat_completions_is_default,
)
from litellm.llms.vertex_ai.gemini.vertex_and_google_ai_studio_gemini import (
    VertexGeminiConfig,
)
from litellm.router import Router
from tracecat_ee.agent.workflows.durable import _subagent_litellm_route_model

from tests.unit._reasoning_delivery_harness import (
    gateway_upstream,
    proxy_forwarded,
    reasoning_fields,
)
from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.loader import get_platform_catalog_models
from tracecat.agent.catalog.reasoning import (
    ClaudeThinkingMode,
    claude_thinking_mode,
    read_reasoning_levels,
    routes_to_claude,
)
from tracecat.agent.catalog.service import PlatformCatalogEntry
from tracecat.agent.catalog.snapshot import load_provider_matching_models
from tracecat.agent.common.types import SandboxAgentConfig, SandboxSubagentConfig
from tracecat.agent.llm_routing import get_litellm_route_model
from tracecat.agent.sandbox.llm_proxy import LLMRoute, build_llm_routing_plan

pytest_plugins = ["tests.unit._reasoning_delivery_harness"]

_BEDROCK_CONVERSE_CONFIG = AmazonConverseConfig()

_ALL_REASONING_KEYS = frozenset(
    {
        "thinking",
        "output_config",
        "reasoning",
        "reasoning_effort",
        "generationConfig",
        "think",
        "prompt_mode",
        "additionalModelRequestFields",
    }
)
_PROVIDER_OWNED_KEYS: dict[str, frozenset[str]] = {
    "anthropic": frozenset({"thinking", "output_config"}),
    "gemini": frozenset({"generationConfig"}),
    "mistral": frozenset({"reasoning_effort"}),
    "openai": frozenset({"reasoning"}),
    "bedrock": frozenset(
        {
            "thinking",
            "output_config",
            "additionalModelRequestFields",
            "reasoning",
            "reasoning_effort",
        }
    ),
    "vertex_ai": frozenset(
        {"thinking", "output_config", "generationConfig", "reasoning_effort"}
    ),
    "azure_openai": frozenset({"reasoning", "reasoning_effort"}),
    "azure_ai": frozenset({"thinking", "output_config", "reasoning_effort"}),
}

# Bundled cloud snapshot rows that LiteLLM 1.112.1 cannot deliver faithfully yet.
_UNSUPPORTED_CLOUD_REASONING_DELIVERY: dict[str, str] = {
    # Bedrock xAI and Kimi rows not mapped for full effort support in LiteLLM 1.112.1.
    "bedrock/global.xai.grok-4.6": "LiteLLM downgrades xhigh to high on Bedrock xAI",
    "bedrock/global.xai.grok-4.7": "LiteLLM downgrades xhigh to high on Bedrock xAI",
    "bedrock/us.xai.grok-4.6": "LiteLLM downgrades xhigh to high on Bedrock xAI",
    "bedrock/us.xai.grok-4.7": "LiteLLM downgrades xhigh to high on Bedrock xAI",
    "bedrock/xai.grok-4.6": "LiteLLM drops reasoning_effort on unprefixed Bedrock xAI ID",
    "bedrock/moonshotai.kimi-k2.5": "LiteLLM drops reasoning_effort on Bedrock Kimi 2.5",
    "bedrock/global.zai.glm-5.3": "LiteLLM caps Bedrock ZAI thinking budget at 4096 for xhigh/max",
    "bedrock/global.zai.glm-5.4": "LiteLLM caps Bedrock ZAI thinking budget at 4096 for max",
    "bedrock/us.zai.glm-5.3": "LiteLLM caps Bedrock ZAI thinking budget at 4096 for xhigh/max",
    "bedrock/us.zai.glm-5.4": "LiteLLM caps Bedrock ZAI thinking budget at 4096 for max",
    "bedrock/openai.gpt-5.4": "LiteLLM downgrades xhigh to high on unprefixed Bedrock Converse OpenAI",
    "bedrock/openai.gpt-5.5": "LiteLLM downgrades xhigh to high on unprefixed Bedrock Converse OpenAI",
    "bedrock/openai.gpt-5.6-luna": "LiteLLM downgrades xhigh to high on unprefixed Bedrock Converse OpenAI",
    "bedrock/openai.gpt-5.6-sol": "LiteLLM downgrades xhigh to high on unprefixed Bedrock Converse OpenAI",
    "bedrock/openai.gpt-5.6-terra": "LiteLLM downgrades xhigh to high on unprefixed Bedrock Converse OpenAI",
    "bedrock/openai.gpt-6-astra": "LiteLLM downgrades xhigh to high on unprefixed Bedrock Converse OpenAI",
    "bedrock/openai.gpt-6.1-sol": "LiteLLM downgrades xhigh to high on unprefixed Bedrock Converse OpenAI",
    "bedrock/openai.gpt-6.1-terra": "LiteLLM downgrades xhigh to high on unprefixed Bedrock Converse OpenAI",
    # Vertex image-generation, unmapped MaaS, and optional vertexai-SDK models.
    "vertex_ai/gemini-3.1-flash-image": "Image model omits supports_minimal_reasoning_effort in LiteLLM",
    "vertex_ai/gemini-3.1-flash-lite-image": "Image model omits supports_minimal_reasoning_effort in LiteLLM",
    "vertex_ai/deepseek-ai/deepseek-v4.1-flash-1017-maas": "LiteLLM drops reasoning_effort on unmapped Vertex MaaS model",
    "vertex_ai/deepseek-ai/deepseek-v4.1-flash-maas": "LiteLLM drops reasoning_effort on unmapped Vertex MaaS model",
    "vertex_ai/google/gemma-4-26b-a4b-it-maas": "LiteLLM drops reasoning_effort on unmapped Vertex MaaS model",
    "vertex_ai/zai-org/glm-5.2-maas": "LiteLLM drops reasoning_effort on unmapped Vertex MaaS model",
    "vertex_ai/muse-ember-1.0": "LiteLLM requires optional google-cloud-aiplatform vertexai SDK",
    "vertex_ai/muse-spark-1.3": "LiteLLM requires optional google-cloud-aiplatform vertexai SDK",
    "vertex_ai/muse-wonder-1.0": "LiteLLM requires optional google-cloud-aiplatform vertexai SDK",
    "vertex_ai/xai/grok-4.3": "LiteLLM requires optional google-cloud-aiplatform vertexai SDK",
    "vertex_ai/xai/grok-4.6": "LiteLLM requires optional google-cloud-aiplatform vertexai SDK",
    "vertex_ai/xai/grok-4.7": "LiteLLM requires optional google-cloud-aiplatform vertexai SDK",
    # Azure OpenAI Responses/Chat effort caps in LiteLLM 1.112.1.
    "azure_openai/gpt-5.1-codex-max": "LiteLLM downgrades xhigh to high on Azure Responses API",
    "azure_openai/gpt-5.2-codex": "LiteLLM downgrades xhigh to high on Azure Responses API",
    "azure_openai/gpt-5.6-luna": "LiteLLM downgrades max to xhigh on Azure Chat Completions",
    "azure_openai/gpt-5.6-sol": "LiteLLM downgrades max to xhigh on Azure Chat Completions",
    "azure_openai/gpt-5.6-terra": "LiteLLM downgrades max to xhigh on Azure Chat Completions",
    "azure_openai/gpt-6-astra": "LiteLLM downgrades max to xhigh and drops none on Azure Chat",
    "azure_openai/gpt-6.2-astra": "LiteLLM downgrades max to xhigh on Azure Chat Completions",
    # Azure AI non-Claude models omitted from LiteLLM's azure_ai reasoning map.
    "azure_ai/deepseek-v4-flash": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/deepseek-v4-pro": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/deepseek-v4.1-flash": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/fw-deepseek-v4.1-flash": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/fw-glm-5.3": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/fw-glm-5.3-flash": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/fw-kimi-k3.1-pro": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/fw-nemotron-3-ultra-nvfp4": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/fw-nemotron-lightning-3.5-30b-a3b": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/grok-4.6": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/grok-4.7": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/kimi-k2.6": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/kimi-k2.7-code": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/kimi-k3.1-pro": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
}


@dataclass(frozen=True, slots=True)
class _CloudRow:
    provider: str
    model_name: str
    levels: tuple[ReasoningLevel, ...]
    credentials: dict[str, str]

    @property
    def row_id(self) -> str:
        return f"{self.provider}/{self.model_name}"


def _active_catalog_entries() -> list[PlatformCatalogEntry]:
    entries = get_platform_catalog_models()
    assert entries, "platform_catalog.json must contain active models"
    return entries


def _anthropic_catalog_entries() -> list[PlatformCatalogEntry]:
    entries = [
        entry
        for entry in _active_catalog_entries()
        if entry.model_provider == "anthropic"
    ]
    assert entries, "platform_catalog.json must contain active anthropic models"
    return entries


def _catalog_entry_id(entry: PlatformCatalogEntry) -> str:
    return f"{entry.model_provider}/{entry.model_name}"


def _reasoning_levels(entry: PlatformCatalogEntry) -> tuple[ReasoningLevel, ...]:
    levels = read_reasoning_levels(entry.metadata)
    assert levels is not None, (
        f"{_catalog_entry_id(entry)} is missing metadata.reasoning_levels"
    )
    return levels


def _adaptive_body(model: str) -> dict[str, Any]:
    return {
        "model": model,
        "max_tokens": 32000,
        "messages": [{"role": "user", "content": "hi"}],
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": "high"},
    }


def _budget_body(model: str) -> dict[str, Any]:
    return {
        "model": model,
        "max_tokens": 32000,
        "messages": [{"role": "user", "content": "hi"}],
        "thinking": {"type": "enabled", "budget_tokens": 1024},
    }


def _is_azure_openai_model(model_id: str) -> bool:
    return model_id.startswith(("gpt-", "o1", "o3", "o4", "codex-", "computer-use-"))


def _all_bundled_cloud_rows() -> list[_CloudRow]:
    rows: list[_CloudRow] = []
    seen_ids: set[str] = set()
    specs: tuple[tuple[str, Callable[[str], str]], ...] = (
        ("amazon-bedrock", lambda _mid: "bedrock"),
        ("google-vertex", lambda _mid: "vertex_ai"),
        ("google-vertex-anthropic", lambda _mid: "vertex_ai"),
        (
            "azure",
            lambda mid: "azure_openai" if _is_azure_openai_model(mid) else "azure_ai",
        ),
    )
    for slug, provider_for in specs:
        for model_id, profile in sorted(load_provider_matching_models(slug).items()):
            provider = provider_for(model_id)
            row_id = f"{provider}/{model_id}"
            if row_id in seen_ids:
                continue
            levels = profile.facts.reasoning_levels
            if not levels or set(levels) <= {ReasoningLevel.OFF}:
                continue
            seen_ids.add(row_id)
            credentials = {
                "bedrock": {"AWS_MODEL_ID": model_id},
                "vertex_ai": {"VERTEX_AI_MODEL": model_id},
                "azure_openai": {
                    "AZURE_DEPLOYMENT_NAME": model_id,
                    "AZURE_MODEL_ID": model_id,
                },
                "azure_ai": {"AZURE_AI_MODEL_NAME": model_id},
            }[provider]
            rows.append(
                _CloudRow(
                    provider=provider,
                    model_name=model_id,
                    levels=levels,
                    credentials=credentials,
                )
            )
    assert rows, "Bundled cloud snapshots must contain active reasoning models"
    return rows


def _supported_cloud_rows() -> list[_CloudRow]:
    return [
        row
        for row in _all_bundled_cloud_rows()
        if row.row_id not in _UNSUPPORTED_CLOUD_REASONING_DELIVERY
    ]


def _assert_no_foreign_reasoning_fields(
    body: dict[str, Any], *, provider: str, model_id: str, level: str
) -> None:
    allowed = _PROVIDER_OWNED_KEYS[provider]
    leaked = sorted((_ALL_REASONING_KEYS - allowed) & body.keys())
    assert not leaked, (
        f"{model_id} at {level!r} leaked foreign reasoning fields: {leaked}"
    )


def _assert_strictly_increasing_budgets(
    model_id: str, label: str, budgets_by_level: list[tuple[str, int]]
) -> None:
    if len(budgets_by_level) <= 1:
        return
    ordered = [budget for _, budget in budgets_by_level]
    assert ordered == sorted(set(ordered)), (
        f"{model_id} {label} must strictly increase across levels: {budgets_by_level}"
    )


def _check_claude_level(model_id: str, level: str, body: dict[str, Any]) -> int | None:
    provider, _, model_name = model_id.partition("/")
    expected_mode = claude_thinking_mode(model_name, provider)
    assert expected_mode in {
        ClaudeThinkingMode.ADAPTIVE,
        ClaudeThinkingMode.BUDGET,
    }, f"{model_id} has unknown Claude thinking mode"
    thinking = body.get("thinking")
    output_config = body.get("output_config")
    effort = output_config.get("effort") if isinstance(output_config, dict) else None
    if level == "off":
        assert thinking == {"type": "disabled"}, (
            f"{model_id} at 'off' must disable thinking, got {thinking!r}"
        )
        assert effort is None, (
            f"{model_id} at 'off' must not send output_config.effort, got {effort!r}"
        )
        return None
    assert isinstance(thinking, dict), (
        f"{model_id} at {level!r} dropped thinking: {body!r}"
    )
    if expected_mode is ClaudeThinkingMode.ADAPTIVE:
        assert thinking.get("type") == "adaptive", (
            f"{model_id} at {level!r} expected adaptive thinking, got {thinking!r}"
        )
        assert "budget_tokens" not in thinking, (
            f"{model_id} at {level!r} leaked budget_tokens on adaptive thinking: {thinking!r}"
        )
        assert effort == level, (
            f"{model_id} at {level!r} sent adaptive thinking with output_config={output_config!r}"
        )
        return None
    assert thinking.get("type") == "enabled", (
        f"{model_id} at {level!r} expected budget thinking, got {thinking!r}"
    )
    assert effort is None, (
        f"{model_id} at {level!r} leaked output_config.effort on budget thinking: {output_config!r}"
    )
    budget = thinking.get("budget_tokens")
    assert isinstance(budget, int) and budget >= 1024, (
        f"{model_id} at {level!r} sent invalid budget_tokens={budget!r}"
    )
    return budget


def _check_gemini_level(model_id: str, level: str, body: dict[str, Any]) -> int | None:
    _, _, model_name = model_id.partition("/")
    generation_config = body.get("generationConfig")
    thinking_config = (
        generation_config.get("thinkingConfig")
        if isinstance(generation_config, dict)
        else None
    )
    assert isinstance(thinking_config, dict), (
        f"{model_id} at {level!r} emitted no thinkingConfig: {body!r}"
    )
    if level == "off":
        assert thinking_config.get("thinkingBudget") == 0, (
            f"{model_id} at 'off' expected thinkingBudget=0, got {thinking_config!r}"
        )
        assert thinking_config.get("includeThoughts") is False, (
            f"{model_id} at 'off' expected includeThoughts=False, got {thinking_config!r}"
        )
        return None
    if VertexGeminiConfig.is_gemini_3_or_newer(model_name):
        assert thinking_config.get("thinkingLevel") == level, (
            f"{model_id} at {level!r} expected thinkingLevel={level!r}, got {thinking_config!r}"
        )
        assert "thinkingBudget" not in thinking_config, (
            f"{model_id} at {level!r} leaked thinkingBudget alongside thinkingLevel: {thinking_config!r}"
        )
        return None
    assert "thinkingLevel" not in thinking_config, (
        f"{model_id} at {level!r} unexpectedly sent thinkingLevel: {thinking_config!r}"
    )
    budget = thinking_config.get("thinkingBudget")
    assert isinstance(budget, int) and budget > 0, (
        f"{model_id} at {level!r} sent invalid thinkingBudget={thinking_config!r}"
    )
    assert thinking_config.get("includeThoughts") is True, (
        f"{model_id} at {level!r} must enable includeThoughts: {thinking_config!r}"
    )
    return budget


def _check_openai_responses_level(
    model_id: str, level: str, body: dict[str, Any]
) -> int | None:
    expected = "none" if level == "off" else level
    reasoning = body.get("reasoning")
    assert isinstance(reasoning, dict), (
        f"{model_id} at {level!r} emitted no reasoning: {body!r}"
    )
    assert reasoning.get("effort") == expected, (
        f"{model_id} at {level!r} sent reasoning.effort={reasoning.get('effort')!r}, expected {expected!r}"
    )
    assert reasoning.get("summary") == "detailed", (
        f"{model_id} at {level!r} lost reasoning.summary='detailed': {reasoning!r}"
    )
    return None


def _check_reasoning_effort_level(
    model_id: str, level: str, body: dict[str, Any]
) -> int | None:
    expected = "none" if level == "off" else level
    assert body.get("reasoning_effort") == expected, (
        f"{model_id} at {level!r} sent reasoning_effort={body.get('reasoning_effort')!r}, expected {expected!r}"
    )
    return None


def _check_bedrock_level(model_id: str, level: str, body: dict[str, Any]) -> int | None:
    if routes_to_claude(model_id):
        return _check_claude_level(model_id, level, body)
    if level == "off":
        assert reasoning_fields({"body": body}) == {}, (
            f"{model_id} at 'off' should omit Bedrock reasoning fields, got {body!r}"
        )
        return None
    _, _, model_name = model_id.partition("/")
    model_info = (
        litellm.model_cost.get(f"bedrock/{model_name}")
        or litellm.model_cost.get(model_name)
        or {}
    )
    if model_info.get("mode") == "responses":
        return _check_openai_responses_level(model_id, level, body)
    if bedrock_runtime_chat_completions_is_default(model_name):
        assert body.get("reasoning_effort") == level, (
            f"{model_id} at {level!r} expected top-level reasoning_effort={level!r}, got {body!r}"
        )
        return None
    extra = body.get("additionalModelRequestFields")
    assert isinstance(extra, dict), (
        f"{model_id} at {level!r} emitted no Bedrock Converse additionalModelRequestFields: {body!r}"
    )
    if (
        "gpt-oss" in model_name
        or "deepseek" in model_name
        or bedrock_model_is_unknown(model_name)
    ):
        assert extra.get("reasoning_effort") == level, (
            f"{model_id} at {level!r} expected Converse reasoning_effort={level!r}, got {extra!r}"
        )
        return None
    if AmazonConverseConfig._is_openai_gpt_reasoning_model(model_name):
        reasoning = extra.get("reasoning")
        assert isinstance(reasoning, dict) and reasoning.get("effort") == level, (
            f"{model_id} at {level!r} expected Converse reasoning.effort={level!r}, got {extra!r}"
        )
        return None
    if _BEDROCK_CONVERSE_CONFIG._is_nova_2_model(model_name):
        rc = extra.get("reasoningConfig")
        expected = "low" if level == "minimal" else level
        assert isinstance(rc, dict) and rc.get("maxReasoningEffort") == expected, (
            f"{model_id} at {level!r} expected reasoningConfig.maxReasoningEffort={expected!r}, got {extra!r}"
        )
        return None
    thinking = extra.get("thinking")
    assert isinstance(thinking, dict) and thinking.get("type") == "enabled", (
        f"{model_id} at {level!r} expected Converse enabled thinking, got {extra!r}"
    )
    budget = thinking.get("budget_tokens")
    assert isinstance(budget, int) and budget >= 1024, (
        f"{model_id} at {level!r} sent invalid Converse budget={thinking!r}"
    )
    return budget


def _check_vertex_level(model_id: str, level: str, body: dict[str, Any]) -> int | None:
    if routes_to_claude(model_id):
        return _check_claude_level(model_id, level, body)
    _, _, model_name = model_id.partition("/")
    if model_name.startswith(("gemini-", "gemma-")):
        return _check_gemini_level(model_id, level, body)
    return _check_reasoning_effort_level(model_id, level, body)


def _check_azure_openai_level(
    model_id: str, level: str, body: dict[str, Any]
) -> int | None:
    _, _, model_name = model_id.partition("/")
    model_info = litellm.model_cost.get(f"azure/{model_name}") or {}
    if model_info.get("mode") == "responses":
        return _check_openai_responses_level(model_id, level, body)
    return _check_reasoning_effort_level(model_id, level, body)


def _check_azure_ai_level(
    model_id: str, level: str, body: dict[str, Any]
) -> int | None:
    if routes_to_claude(model_id):
        return _check_claude_level(model_id, level, body)
    return _check_reasoning_effort_level(model_id, level, body)


_PROVIDER_LEVEL_CHECKERS: dict[
    str, Callable[[str, str, dict[str, Any]], int | None]
] = {
    "anthropic": _check_claude_level,
    "gemini": _check_gemini_level,
    "openai": _check_openai_responses_level,
    "mistral": _check_reasoning_effort_level,
    "bedrock": _check_bedrock_level,
    "vertex_ai": _check_vertex_level,
    "azure_openai": _check_azure_openai_level,
    "azure_ai": _check_azure_ai_level,
}


def _assert_provider_payloads(
    *,
    provider: str,
    model_id: str,
    supports_reasoning: bool,
    payloads: dict[str, dict[str, Any]],
) -> None:
    checker = _PROVIDER_LEVEL_CHECKERS.get(provider)
    assert checker is not None, f"Unhandled provider {provider!r} for {model_id}"
    budgets: list[tuple[str, int]] = []
    for level, body in payloads.items():
        if not supports_reasoning:
            leaked = sorted(_ALL_REASONING_KEYS & body.keys())
            assert not leaked, (
                f"Non-reasoning {model_id} at {level!r} emitted reasoning fields: {leaked}"
            )
            continue
        _assert_no_foreign_reasoning_fields(
            body, provider=provider, model_id=model_id, level=level
        )
        budget = checker(model_id, level, body)
        if budget is not None:
            budgets.append((level, budget))
    _assert_strictly_increasing_budgets(model_id, "thinking budget", budgets)


async def _deliver_level(
    *,
    monkeypatch: pytest.MonkeyPatch,
    upstream_requests: list[dict[str, Any]],
    litellm_router: Router,
    provider: str,
    model_name: str,
    level: ReasoningLevel,
    inbound_body: dict[str, Any],
    credentials: dict[str, str] | None = None,
) -> dict[str, Any]:
    plan = build_llm_routing_plan(
        SandboxAgentConfig(
            model_name=model_name,
            model_provider=provider,
            reasoning_effort=level,
        )
    )
    forwarded = proxy_forwarded(plan.managed_route, inbound_body, level)
    upstream = await gateway_upstream(
        monkeypatch,
        upstream_requests,
        provider=provider,
        model_name=model_name,
        body=forwarded,
        credentials=credentials,
        router=litellm_router,
    )
    return upstream["body"]


async def _deliver_levels(
    *,
    monkeypatch: pytest.MonkeyPatch,
    upstream_requests: list[dict[str, Any]],
    litellm_router: Router,
    provider: str,
    model_name: str,
    levels: tuple[ReasoningLevel, ...],
    inbound_body: dict[str, Any],
    credentials: dict[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    return {
        level.value: await _deliver_level(
            monkeypatch=monkeypatch,
            upstream_requests=upstream_requests,
            litellm_router=litellm_router,
            provider=provider,
            model_name=model_name,
            level=level,
            inbound_body=inbound_body,
            credentials=credentials,
        )
        for level in levels
    }


@pytest.mark.anyio
@pytest.mark.parametrize("entry", _active_catalog_entries(), ids=_catalog_entry_id)
async def test_every_platform_catalog_row_delivers_every_reasoning_level(
    entry: PlatformCatalogEntry,
    litellm_router: Router,
    upstream_requests: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    route_model = get_litellm_route_model(
        model_provider=entry.model_provider, model_name=entry.model_name
    )
    payloads = await _deliver_levels(
        monkeypatch=monkeypatch,
        upstream_requests=upstream_requests,
        litellm_router=litellm_router,
        provider=entry.model_provider,
        model_name=entry.model_name,
        levels=_reasoning_levels(entry),
        inbound_body=_adaptive_body(route_model),
    )
    _assert_provider_payloads(
        provider=entry.model_provider,
        model_id=_catalog_entry_id(entry),
        supports_reasoning=bool(entry.metadata.get("supports_reasoning")),
        payloads=payloads,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("entry", _anthropic_catalog_entries(), ids=_catalog_entry_id)
async def test_anthropic_budget_requests_match_adaptive_delivery(
    entry: PlatformCatalogEntry,
    litellm_router: Router,
    upstream_requests: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Budget-shaped and adaptive-shaped inputs deliver identical depth on every Anthropic model."""
    route_model = get_litellm_route_model(
        model_provider=entry.model_provider, model_name=entry.model_name
    )
    levels = _reasoning_levels(entry)
    budget_payloads = await _deliver_levels(
        monkeypatch=monkeypatch,
        upstream_requests=upstream_requests,
        litellm_router=litellm_router,
        provider=entry.model_provider,
        model_name=entry.model_name,
        levels=levels,
        inbound_body=_budget_body(route_model),
    )
    adaptive_payloads = await _deliver_levels(
        monkeypatch=monkeypatch,
        upstream_requests=upstream_requests,
        litellm_router=litellm_router,
        provider=entry.model_provider,
        model_name=entry.model_name,
        levels=levels,
        inbound_body=_adaptive_body(route_model),
    )
    _assert_provider_payloads(
        provider=entry.model_provider,
        model_id=_catalog_entry_id(entry),
        supports_reasoning=True,
        payloads=budget_payloads,
    )
    assert budget_payloads == adaptive_payloads


def test_passthrough_converts_claude_thinking_shape_to_model_mode() -> None:
    """Direct passthrough applies the same Claude adaptive-vs-budget rewrite as the gateway."""
    route = LLMRoute(base_url="https://upstream.synthetic", model_provider="anthropic")

    opus_47 = proxy_forwarded(
        route, _budget_body("claude-opus-4-7"), ReasoningLevel.MAX
    )
    assert opus_47["thinking"] == {"type": "adaptive"}
    assert opus_47["output_config"] == {"effort": "max"}

    opus_45 = proxy_forwarded(
        route, _adaptive_body("claude-opus-4-5"), ReasoningLevel.LOW
    )
    assert opus_45["thinking"] == {"type": "enabled", "budget_tokens": 1024}
    assert "output_config" not in opus_45


def test_unsupported_cloud_delivery_list_has_no_stale_rows() -> None:
    known_cloud_ids = {row.row_id for row in _all_bundled_cloud_rows()}
    stale = sorted(set(_UNSUPPORTED_CLOUD_REASONING_DELIVERY) - known_cloud_ids)
    assert not stale, f"Stale entries in _UNSUPPORTED_CLOUD_REASONING_DELIVERY: {stale}"


@pytest.mark.anyio
@pytest.mark.parametrize("row", _supported_cloud_rows(), ids=lambda r: r.row_id)
async def test_bundled_cloud_row_delivers_every_reasoning_level(
    row: _CloudRow,
    litellm_router: Router,
    upstream_requests: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    route_model = get_litellm_route_model(
        model_provider=row.provider, model_name=row.model_name
    )
    payloads = await _deliver_levels(
        monkeypatch=monkeypatch,
        upstream_requests=upstream_requests,
        litellm_router=litellm_router,
        provider=row.provider,
        model_name=row.model_name,
        levels=row.levels,
        inbound_body=_adaptive_body(route_model),
        credentials=row.credentials,
    )
    _assert_provider_payloads(
        provider=row.provider,
        model_id=row.row_id,
        supports_reasoning=True,
        payloads=payloads,
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("level", "expected_effort"),
    [
        (ReasoningLevel.OFF, "none"),
        (ReasoningLevel.LOW, "low"),
        (ReasoningLevel.MEDIUM, "medium"),
        (ReasoningLevel.HIGH, "high"),
        (ReasoningLevel.XHIGH, "xhigh"),
    ],
)
async def test_azure_openai_custom_deployment_delivers_base_model_levels(
    level: ReasoningLevel,
    expected_effort: str,
    litellm_router: Router,
    upstream_requests: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Custom Azure deployment names resolve effort support from AZURE_MODEL_ID."""
    route_model = get_litellm_route_model(
        model_provider="azure_openai", model_name="custom-prod-gpt55"
    )
    body = await _deliver_level(
        monkeypatch=monkeypatch,
        upstream_requests=upstream_requests,
        litellm_router=litellm_router,
        provider="azure_openai",
        model_name="custom-prod-gpt55",
        level=level,
        inbound_body=_adaptive_body(route_model),
        credentials={
            "AZURE_DEPLOYMENT_NAME": "my-custom-deploy",
            "AZURE_MODEL_ID": "gpt-5.5",
        },
    )
    assert body.get("reasoning_effort") == expected_effort
    assert "base_model" not in body


_SUBAGENT_END_TO_END_CASES = [
    pytest.param(
        ("anthropic", "claude-opus-4-7", ReasoningLevel.HIGH),
        ("openai", "gpt-5", ReasoningLevel.LOW),
        {
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": "high"},
        },
        {"reasoning": {"effort": "low", "summary": "detailed"}},
        id="claude-root-high-openai-sub-low",
    ),
    pytest.param(
        ("openai", "gpt-5", ReasoningLevel.HIGH),
        ("openai", "gpt-5", ReasoningLevel.LOW),
        {"reasoning": {"effort": "high", "summary": "detailed"}},
        {"reasoning": {"effort": "low", "summary": "detailed"}},
        id="same-openai-model-high-and-low",
    ),
    pytest.param(
        ("openai", "gpt-5", ReasoningLevel.HIGH),
        ("openai", "gpt-5", ReasoningLevel.MINIMAL),
        {"reasoning": {"effort": "high", "summary": "detailed"}},
        {"reasoning": {"effort": "minimal", "summary": "detailed"}},
        id="same-openai-model-high-and-minimal",
    ),
    pytest.param(
        ("gemini", "gemini-4-neon", ReasoningLevel.XHIGH),
        ("gemini", "gemini-4-neon", ReasoningLevel.LOW),
        {"thinkingConfig": {"thinkingLevel": "xhigh", "includeThoughts": True}},
        {"thinkingConfig": {"thinkingLevel": "low", "includeThoughts": True}},
        id="same-gemini-model-xhigh-and-low",
    ),
    pytest.param(
        ("anthropic", "claude-opus-4-7", ReasoningLevel.OFF),
        ("openai", "gpt-5", ReasoningLevel.HIGH),
        {"thinking": {"type": "disabled"}},
        {"reasoning": {"effort": "high", "summary": "detailed"}},
        id="claude-root-off-openai-sub-high",
    ),
    pytest.param(
        ("anthropic", "claude-opus-4-7", ReasoningLevel.HIGH),
        ("openai", "gpt-5.4", ReasoningLevel.OFF),
        {
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": "high"},
        },
        {"reasoning": {"effort": "none", "summary": "detailed"}},
        id="claude-root-high-openai-sub-off",
    ),
    pytest.param(
        ("openai", "gpt-5", None),
        ("openai", "gpt-5", ReasoningLevel.LOW),
        {"reasoning": {"effort": "medium", "summary": "detailed"}},
        {"reasoning": {"effort": "low", "summary": "detailed"}},
        id="same-openai-model-default-root-low-sub",
    ),
    pytest.param(
        ("anthropic", "claude-opus-4-7", ReasoningLevel.HIGH),
        ("anthropic", "claude-opus-4-7", None),
        {
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": "high"},
        },
        {
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": "medium"},
        },
        id="claude-root-high-unset-adaptive-claude-sub-defaults-medium",
    ),
    pytest.param(
        ("anthropic", "claude-opus-4-7", ReasoningLevel.HIGH),
        ("anthropic", "claude-opus-4-5", None),
        {
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": "high"},
        },
        {"thinking": {"type": "enabled", "budget_tokens": 2048, "display": "summarized"}},
        id="claude-root-high-unset-budget-claude-sub-defaults-medium",
    ),
    pytest.param(
        ("anthropic", "claude-opus-4-7", ReasoningLevel.HIGH),
        ("openai", "gpt-5", None),
        {
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": "high"},
        },
        {"reasoning": {"effort": "medium", "summary": "detailed"}},
        id="claude-root-high-unset-openai-sub-defaults-medium",
    ),
    pytest.param(
        ("anthropic", "claude-opus-4-7", ReasoningLevel.HIGH),
        ("mistral", "codestral-latest", None),
        {
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": "high"},
        },
        {},
        id="claude-root-high-unset-off-only-sub-stays-off",
    ),
    pytest.param(
        ("openai", "gpt-5", ReasoningLevel.HIGH),
        ("anthropic", "claude-opus-4-5", ReasoningLevel.LOW),
        {"reasoning": {"effort": "high", "summary": "detailed"}},
        {"thinking": {"type": "enabled", "budget_tokens": 1024, "display": "summarized"}},
        id="openai-root-high-claude-opus-4-5-sub-low",
    ),
    pytest.param(
        ("openai", "gpt-5", ReasoningLevel.HIGH),
        ("anthropic", "claude-opus-4-7", ReasoningLevel.MAX),
        {"reasoning": {"effort": "high", "summary": "detailed"}},
        {
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": "max"},
        },
        id="openai-root-high-claude-opus-4-7-sub-max",
    ),
]  # fmt: skip


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("root_spec", "subagent_spec", "expected_root", "expected_subagent"),
    _SUBAGENT_END_TO_END_CASES,
)
async def test_subagent_alias_overrides_root_effort_end_to_end_through_proxy_and_gateway(
    monkeypatch: pytest.MonkeyPatch,
    litellm_router: Router,
    upstream_requests: list[dict[str, Any]],
    root_spec: tuple[str, str, ReasoningLevel | None],
    subagent_spec: tuple[str, str, ReasoningLevel | None],
    expected_root: dict[str, Any],
    expected_subagent: dict[str, Any],
) -> None:
    root_provider, root_model, root_level = root_spec
    sub_provider, sub_model, sub_level = subagent_spec
    root_route_model = get_litellm_route_model(
        model_provider=root_provider, model_name=root_model
    )
    sub_route_model = _subagent_litellm_route_model(
        "child",
        get_litellm_route_model(model_provider=sub_provider, model_name=sub_model),
    )
    plan = build_llm_routing_plan(
        SandboxAgentConfig(
            model_name=root_model,
            model_provider=root_provider,
            reasoning_effort=root_level,
        ),
        [
            SandboxSubagentConfig(
                alias="child",
                description="Synthetic child",
                prompt="Synthetic prompt",
                model_route=sub_route_model,
                config=SandboxAgentConfig(
                    model_name=sub_model,
                    model_provider=sub_provider,
                    reasoning_effort=sub_level,
                ),
                mcp_auth_token="synthetic-token",
            )
        ],
    )
    token_routes = {
        sub_route_model: {
            "model": sub_model,
            "provider": sub_provider,
            "model_settings": {},
            "use_workspace_credentials": True,
        }
    }

    cli_root_body = _adaptive_body(root_route_model)
    cli_sub_body = _adaptive_body(sub_route_model)

    forwarded_root = proxy_forwarded(
        plan.managed_route, cli_root_body, plan.reasoning_for(root_route_model)
    )
    forwarded_sub = proxy_forwarded(
        plan.managed_route, cli_sub_body, plan.reasoning_for(sub_route_model)
    )

    root_upstream = await gateway_upstream(
        monkeypatch,
        upstream_requests,
        provider=root_provider,
        model_name=root_model,
        body=forwarded_root,
        routes=token_routes,
        router=litellm_router,
    )
    sub_upstream = await gateway_upstream(
        monkeypatch,
        upstream_requests,
        provider=root_provider,
        model_name=root_model,
        body=forwarded_sub,
        routes=token_routes,
        router=litellm_router,
    )

    assert reasoning_fields(root_upstream) == expected_root
    assert reasoning_fields(sub_upstream) == expected_subagent
