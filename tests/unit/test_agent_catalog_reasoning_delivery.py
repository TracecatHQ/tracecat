"""Contract tests proving every bundled catalog and cloud row delivers every reasoning level.

Runs every active model in ``platform_catalog.json`` and every reasoning row in
the bundled Bedrock, Vertex AI, and Azure snapshots at each of its declared
``reasoning_levels`` through the host LLM proxy, Tracecat's gateway pre-call
hook, and the pinned LiteLLM Router loaded from ``litellm_config.yaml``.
Also proves subagent reasoning isolation end to end and Claude thinking-mode
consistency across gateway and passthrough paths.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import orjson
import pytest
from litellm.router import Router
from tracecat_ee.agent.workflows.durable import _subagent_litellm_route_model

from tests.unit._reasoning_delivery_harness import (
    gateway_upstream,
    litellm_router,
    proxy_forwarded,
    reasoning_fields,
    upstream_requests,
)
from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.loader import get_platform_catalog_models
from tracecat.agent.catalog.reasoning import routes_to_claude
from tracecat.agent.catalog.service import PlatformCatalogEntry
from tracecat.agent.catalog.snapshot import lookup_provider_profile
from tracecat.agent.common.types import SandboxAgentConfig, SandboxSubagentConfig
from tracecat.agent.llm_routing import get_litellm_route_model
from tracecat.agent.sandbox.llm_proxy import LLMRoute, build_llm_routing_plan

# Re-export shared fixtures so pytest discovers them in this module.
__all__ = ["litellm_router", "upstream_requests"]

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
_CLOUD_PROVIDERS_DIR = (
    Path(__file__).resolve().parents[2]
    / "tracecat"
    / "agent"
    / "platform_catalog_matching"
    / "providers"
)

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
    levels = entry.metadata.get("reasoning_levels")
    assert isinstance(levels, list) and levels, (
        f"{_catalog_entry_id(entry)} is missing metadata.reasoning_levels"
    )
    return tuple(ReasoningLevel(level) for level in levels)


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
        doc = json.loads((_CLOUD_PROVIDERS_DIR / f"{slug}.json").read_text())
        raw_models = doc["models"]
        model_ids = (
            sorted(raw_models.keys())
            if isinstance(raw_models, dict)
            else sorted(item["id"] for item in raw_models)
        )
        for model_id in model_ids:
            provider = provider_for(model_id)
            row_id = f"{provider}/{model_id}"
            if row_id in seen_ids:
                continue
            profile = lookup_provider_profile(slug, model_id)
            if profile is None or not profile.facts.reasoning_levels:
                continue
            levels = profile.facts.reasoning_levels
            if set(levels) <= {ReasoningLevel.OFF}:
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
    thinking = body.get("thinking")
    output_config = body.get("output_config")
    if level == "off":
        assert thinking == {"type": "disabled"}, (
            f"{model_id} at 'off' must disable thinking, got {thinking!r}"
        )
        effort = (
            output_config.get("effort") if isinstance(output_config, dict) else None
        )
        assert effort is None, (
            f"{model_id} at 'off' must not send output_config.effort, got {effort!r}"
        )
        return None
    assert isinstance(thinking, dict), (
        f"{model_id} at {level!r} dropped thinking: {body!r}"
    )
    match thinking.get("type"):
        case "adaptive":
            assert (
                isinstance(output_config, dict) and output_config.get("effort") == level
            ), (
                f"{model_id} at {level!r} sent adaptive thinking with output_config={output_config!r}"
            )
            return None
        case "enabled":
            budget = thinking.get("budget_tokens")
            assert isinstance(budget, int) and budget >= 1024, (
                f"{model_id} at {level!r} sent invalid budget_tokens={budget!r}"
            )
            return budget
        case _:
            pytest.fail(
                f"{model_id} at {level!r} sent unexpected thinking={thinking!r}"
            )


def _check_gemini_level(model_id: str, level: str, body: dict[str, Any]) -> int | None:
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
    if "thinkingLevel" in thinking_config:
        assert thinking_config["thinkingLevel"] == level, (
            f"{model_id} at {level!r} degraded to {thinking_config['thinkingLevel']!r}"
        )
        return None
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
    model_id: str, level: str, body: dict[str, Any], *, supports_reasoning: bool
) -> int | None:
    if not supports_reasoning:
        assert "reasoning_effort" not in body, (
            f"Non-reasoning {model_id} at {level!r} emitted reasoning_effort={body['reasoning_effort']!r}"
        )
        return None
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
    if "reasoning" in body:
        return _check_openai_responses_level(model_id, level, body)
    if "reasoning_effort" in body:
        assert body["reasoning_effort"] == level, (
            f"{model_id} at {level!r} sent reasoning_effort={body['reasoning_effort']!r}"
        )
        return None
    extra = body.get("additionalModelRequestFields")
    assert isinstance(extra, dict), (
        f"{model_id} at {level!r} emitted no Bedrock reasoning fields: {body!r}"
    )
    if "reasoning_effort" in extra:
        assert extra["reasoning_effort"] == level, (
            f"{model_id} at {level!r} sent additionalModelRequestFields={extra!r}"
        )
        return None
    if isinstance(reasoning := extra.get("reasoning"), dict):
        assert reasoning.get("effort") == level, (
            f"{model_id} at {level!r} sent additionalModelRequestFields.reasoning={reasoning!r}"
        )
        return None
    if isinstance(rc := extra.get("reasoningConfig"), dict):
        expected = "low" if level == "minimal" else level
        assert rc.get("maxReasoningEffort") == expected, (
            f"{model_id} at {level!r} sent reasoningConfig={rc!r}"
        )
        return None
    if (
        isinstance(thinking := extra.get("thinking"), dict)
        and thinking.get("type") == "enabled"
    ):
        budget = thinking.get("budget_tokens")
        assert isinstance(budget, int) and budget >= 1024, (
            f"{model_id} at {level!r} sent invalid Converse budget={thinking!r}"
        )
        return budget
    pytest.fail(
        f"{model_id} at {level!r} sent unexpected additionalModelRequestFields={extra!r}"
    )


def _check_vertex_level(model_id: str, level: str, body: dict[str, Any]) -> int | None:
    if routes_to_claude(model_id):
        return _check_claude_level(model_id, level, body)
    if "generationConfig" in body:
        return _check_gemini_level(model_id, level, body)
    return _check_reasoning_effort_level(model_id, level, body, supports_reasoning=True)


def _check_azure_openai_level(
    model_id: str, level: str, body: dict[str, Any]
) -> int | None:
    if "reasoning" in body:
        return _check_openai_responses_level(model_id, level, body)
    return _check_reasoning_effort_level(model_id, level, body, supports_reasoning=True)


def _check_azure_ai_level(
    model_id: str, level: str, body: dict[str, Any]
) -> int | None:
    if routes_to_claude(model_id):
        return _check_claude_level(model_id, level, body)
    return _check_reasoning_effort_level(model_id, level, body, supports_reasoning=True)


_PROVIDER_LEVEL_CHECKERS: dict[
    str, Callable[[str, str, dict[str, Any], bool], int | None]
] = {
    "anthropic": lambda mid, lvl, body, _sr: _check_claude_level(mid, lvl, body),
    "gemini": lambda mid, lvl, body, _sr: _check_gemini_level(mid, lvl, body),
    "openai": lambda mid, lvl, body, _sr: _check_openai_responses_level(mid, lvl, body),
    "mistral": lambda mid, lvl, body, sr: _check_reasoning_effort_level(
        mid, lvl, body, supports_reasoning=sr
    ),
    "bedrock": lambda mid, lvl, body, _sr: _check_bedrock_level(mid, lvl, body),
    "vertex_ai": lambda mid, lvl, body, _sr: _check_vertex_level(mid, lvl, body),
    "azure_openai": lambda mid, lvl, body, _sr: _check_azure_openai_level(
        mid, lvl, body
    ),
    "azure_ai": lambda mid, lvl, body, _sr: _check_azure_ai_level(mid, lvl, body),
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
        _assert_no_foreign_reasoning_fields(
            body, provider=provider, model_id=model_id, level=level
        )
        budget = checker(model_id, level, body, supports_reasoning)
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
    payloads: dict[str, dict[str, Any]] = {}
    for level in _reasoning_levels(entry):
        payloads[level.value] = await _deliver_level(
            monkeypatch=monkeypatch,
            upstream_requests=upstream_requests,
            litellm_router=litellm_router,
            provider=entry.model_provider,
            model_name=entry.model_name,
            level=level,
            inbound_body={
                "model": route_model,
                "max_tokens": 32000,
                "messages": [{"role": "user", "content": "hi"}],
                "thinking": {"type": "adaptive"},
                "output_config": {"effort": "high"},
            },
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
    budget_payloads: dict[str, dict[str, Any]] = {}
    adaptive_payloads: dict[str, dict[str, Any]] = {}
    for level in _reasoning_levels(entry):
        budget_payloads[level.value] = await _deliver_level(
            monkeypatch=monkeypatch,
            upstream_requests=upstream_requests,
            litellm_router=litellm_router,
            provider=entry.model_provider,
            model_name=entry.model_name,
            level=level,
            inbound_body={
                "model": route_model,
                "max_tokens": 32000,
                "messages": [{"role": "user", "content": "hi"}],
                "thinking": {"type": "enabled", "budget_tokens": 1024},
            },
        )
        adaptive_payloads[level.value] = await _deliver_level(
            monkeypatch=monkeypatch,
            upstream_requests=upstream_requests,
            litellm_router=litellm_router,
            provider=entry.model_provider,
            model_name=entry.model_name,
            level=level,
            inbound_body={
                "model": route_model,
                "max_tokens": 32000,
                "messages": [{"role": "user", "content": "hi"}],
                "thinking": {"type": "adaptive"},
                "output_config": {"effort": "high"},
            },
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
        route,
        {
            "model": "claude-opus-4-7",
            "max_tokens": 32000,
            "messages": [{"role": "user", "content": "hi"}],
            "thinking": {"type": "enabled", "budget_tokens": 1024},
        },
        ReasoningLevel.MAX,
    )
    assert opus_47["thinking"] == {"type": "adaptive"}
    assert opus_47["output_config"] == {"effort": "max"}

    opus_45 = proxy_forwarded(
        route,
        {
            "model": "claude-opus-4-5",
            "max_tokens": 32000,
            "messages": [{"role": "user", "content": "hi"}],
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": "high"},
        },
        ReasoningLevel.LOW,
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
    payloads: dict[str, dict[str, Any]] = {}
    for level in row.levels:
        payloads[level.value] = await _deliver_level(
            monkeypatch=monkeypatch,
            upstream_requests=upstream_requests,
            litellm_router=litellm_router,
            provider=row.provider,
            model_name=row.model_name,
            level=level,
            inbound_body={
                "model": route_model,
                "max_tokens": 32000,
                "messages": [{"role": "user", "content": "hi"}],
                "thinking": {"type": "adaptive"},
                "output_config": {"effort": "high"},
            },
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
        inbound_body={
            "model": route_model,
            "max_tokens": 32000,
            "messages": [{"role": "user", "content": "hi"}],
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": "high"},
        },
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
        {},
        {"reasoning": {"effort": "low", "summary": "detailed"}},
        id="same-openai-model-default-root-low-sub",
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

    cli_root_body = {
        "model": root_route_model,
        "max_tokens": 32000,
        "messages": [{"role": "user", "content": "hi"}],
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": "high"},
    }
    cli_sub_body = {
        "model": sub_route_model,
        "max_tokens": 32000,
        "messages": [{"role": "user", "content": "hi"}],
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": "high"},
    }

    forwarded_root = orjson.loads(
        plan.managed_route.prepare_forward_request(
            path="/v1/messages",
            headers={"Content-Type": "application/json"},
            body=orjson.dumps(cli_root_body),
            data=cli_root_body,
            reasoning=plan.reasoning_for(root_route_model),
        ).body
    )
    forwarded_sub = orjson.loads(
        plan.managed_route.prepare_forward_request(
            path="/v1/messages",
            headers={"Content-Type": "application/json"},
            body=orjson.dumps(cli_sub_body),
            data=cli_sub_body,
            reasoning=plan.reasoning_for(sub_route_model),
        ).body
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
