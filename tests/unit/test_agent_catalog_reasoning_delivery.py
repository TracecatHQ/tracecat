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

import pytest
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
    read_reasoning_levels,
    routes_to_claude,
)
from tracecat.agent.catalog.service import PlatformCatalogEntry
from tracecat.agent.catalog.snapshot import load_provider_matching_models
from tracecat.agent.common.types import SandboxAgentConfig, SandboxSubagentConfig
from tracecat.agent.llm_routing import get_litellm_route_model
from tracecat.agent.sandbox.llm_proxy import LLMRoute, build_llm_routing_plan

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
    "bedrock/openai.gpt-6.3-astra": "LiteLLM downgrades xhigh to high on unprefixed Bedrock Converse OpenAI",
    "bedrock/nvidia.nemotron-nano-3-30b": "LiteLLM drops reasoning_effort on Bedrock Nvidia",
    # Vertex image-generation, unmapped MaaS, and optional vertexai-SDK models.
    "vertex_ai/gemini-3.1-flash-image": "Image model omits supports_minimal_reasoning_effort in LiteLLM",
    "vertex_ai/gemini-3.1-flash-lite-image": "Image model omits supports_minimal_reasoning_effort in LiteLLM",
    "vertex_ai/gemini-robotics-er-2-streaming-preview": "LiteLLM downgrades minimal to low on Vertex Gemini Robotics ER preview",
    "vertex_ai/deepseek-ai/deepseek-v4.1-flash-1017-maas": "LiteLLM drops reasoning_effort on unmapped Vertex MaaS model",
    "vertex_ai/deepseek-ai/deepseek-v4.1-flash-maas": "LiteLLM drops reasoning_effort on unmapped Vertex MaaS model",
    "vertex_ai/google/gemma-4-26b-a4b-it-maas": "LiteLLM drops reasoning_effort on unmapped Vertex MaaS model",
    "vertex_ai/zai-org/glm-5.2-maas": "LiteLLM drops reasoning_effort on unmapped Vertex MaaS model",
    "vertex_ai/muse-ember-1.0": "LiteLLM requires optional google-cloud-aiplatform vertexai SDK",
    "vertex_ai/muse-ember-1.1": "LiteLLM requires optional google-cloud-aiplatform vertexai SDK",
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
    "azure_openai/gpt-6.3-astra": "LiteLLM downgrades max to xhigh on Azure Chat Completions",
    # Azure AI non-Claude models omitted from LiteLLM's azure_ai reasoning map.
    "azure_ai/deepseek-v4-flash": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/deepseek-v4-flash-0731": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/deepseek-v4-pro": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/deepseek-v4.1-flash": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/deepseek-v4.1-flash-1017": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/fw-deepseek-v4.1-flash": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/fw-glm-5.3": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/fw-glm-5.3-flash": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/fw-kimi-k3.1-pro": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/fw-nemotron-3-ultra-nvfp4": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/fw-nemotron-lightning-3.5-30b-a3b": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/grok-4.3": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/grok-4.6": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/grok-4.7": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/kimi-k2.6": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/kimi-k2.7-code": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/kimi-k3.1-pro": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/mistral-large-4-latest": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/mistral-medium-3-5": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/muse-ember-1.1": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/muse-spark-1.3": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
    "azure_ai/muse-wonder-1.0": "LiteLLM drops reasoning_effort on unmapped azure_ai model",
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


# Hand-pinned expected wire-shape families, independent of production classifiers.
_ADAPTIVE_CLAUDE_FAMILIES = (
    "claude-opus-4-6",
    "claude-sonnet-4-6",
    "claude-opus-4-7",
    "claude-opus-4-8",
    "claude-opus-5",
    "claude-sonnet-5",
    "claude-haiku-5",
    "claude-fable-5",
)
_BUDGET_CLAUDE_FAMILIES = (
    "claude-haiku-4-5",
    "claude-opus-4-5",
    "claude-sonnet-4-5",
    "claude-opus-4-1",
    "claude-opus-4@",
    "claude-sonnet-4@",
)
_GEMINI_BUDGET_MODELS = frozenset(
    {"gemini-2.5-flash-lite", "gemma-4-26b-a4b-it", "gemma-4-31b-it"}
)
_AZURE_OPENAI_RESPONSES_MODELS = frozenset(
    {
        "gpt-5-codex",
        "gpt-5-pro",
        "gpt-5.1-codex",
        "gpt-5.1-codex-mini",
        "gpt-5.3-codex",
        "gpt-5.4-pro",
    }
)
_BEDROCK_RESPONSES_MODELS = frozenset(
    {"in.openai.gpt-5.6-luna", "in.openai.gpt-5.6-terra"}
)
_BEDROCK_CHAT_EFFORT_PREFIXES = (
    "global.openai.gpt-",
    "us.openai.gpt-5.6",
    "us.openai.gpt-6",
)
_BEDROCK_CONVERSE_REASONING_MODELS = frozenset(
    {
        "openai.gpt-6-luna",
        "openai.gpt-6-sol",
        "openai.gpt-6.2-astra",
        "openai.gpt-6.2-sol",
        "us.openai.gpt-5.4",
        "us.openai.gpt-5.5",
    }
)
_BEDROCK_CONVERSE_NOVA_MODELS = frozenset(
    {
        "amazon.nova-2-lite-v1:0",
        "eu.amazon.nova-2-lite-v1:0",
        "us.amazon.nova-2-lite-v1:0",
    }
)
_BEDROCK_CONVERSE_EFFORT_PREFIXES = (
    "deepseek.",
    "google.gemma-",
    "openai.gpt-oss-",
    "us-gov.openai.gpt-oss-",
    "xai.grok-",
)
_BEDROCK_CONVERSE_THINKING_PREFIXES = (
    "global.amazon.ergo-",
    "us.amazon.ergo-",
    "global.amazon.nova-2-",
    "jp.amazon.nova-2-",
    "global.moonshotai.kimi-",
    "in.moonshotai.kimi-",
    "us.moonshotai.kimi-",
    "nvidia.nemotron-",
    "qwen.qwen3-",
    "zai.glm-",
)

# Exact expected wire reasoning fields keyed by (shape, level).
_EXPECTED_REASONING_FIELDS: dict[str, dict[str, dict[str, Any]]] = {
    "claude-adaptive": {
        "off": {"thinking": {"type": "disabled"}},
        "low": {
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": "low"},
        },
        "medium": {
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": "medium"},
        },
        "high": {
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": "high"},
        },
        "xhigh": {
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": "xhigh"},
        },
        "max": {
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": "max"},
        },
    },
    "claude-budget": {
        "off": {"thinking": {"type": "disabled"}},
        "low": {
            "thinking": {
                "type": "enabled",
                "budget_tokens": 1024,
                "display": "summarized",
            }
        },
        "medium": {
            "thinking": {
                "type": "enabled",
                "budget_tokens": 2048,
                "display": "summarized",
            }
        },
        "high": {
            "thinking": {
                "type": "enabled",
                "budget_tokens": 4096,
                "display": "summarized",
            }
        },
    },
    "gemini-level": {
        "off": {"thinkingConfig": {"thinkingBudget": 0, "includeThoughts": False}},
        "minimal": {
            "thinkingConfig": {"thinkingLevel": "minimal", "includeThoughts": True}
        },
        "low": {"thinkingConfig": {"thinkingLevel": "low", "includeThoughts": True}},
        "medium": {
            "thinkingConfig": {"thinkingLevel": "medium", "includeThoughts": True}
        },
        "high": {"thinkingConfig": {"thinkingLevel": "high", "includeThoughts": True}},
        "xhigh": {
            "thinkingConfig": {"thinkingLevel": "xhigh", "includeThoughts": True}
        },
    },
    "gemini-budget": {
        "off": {"thinkingConfig": {"thinkingBudget": 0, "includeThoughts": False}},
        "low": {"thinkingConfig": {"thinkingBudget": 1024, "includeThoughts": True}},
        "medium": {"thinkingConfig": {"thinkingBudget": 2048, "includeThoughts": True}},
        "high": {"thinkingConfig": {"thinkingBudget": 4096, "includeThoughts": True}},
    },
    "openai-responses": {
        "off": {"reasoning": {"effort": "none", "summary": "detailed"}},
        "minimal": {"reasoning": {"effort": "minimal", "summary": "detailed"}},
        "low": {"reasoning": {"effort": "low", "summary": "detailed"}},
        "medium": {"reasoning": {"effort": "medium", "summary": "detailed"}},
        "high": {"reasoning": {"effort": "high", "summary": "detailed"}},
        "xhigh": {"reasoning": {"effort": "xhigh", "summary": "detailed"}},
        "max": {"reasoning": {"effort": "max", "summary": "detailed"}},
    },
    "chat-effort": {
        "off": {"reasoning_effort": "none"},
        "minimal": {"reasoning_effort": "minimal"},
        "low": {"reasoning_effort": "low"},
        "medium": {"reasoning_effort": "medium"},
        "high": {"reasoning_effort": "high"},
        "xhigh": {"reasoning_effort": "xhigh"},
        "max": {"reasoning_effort": "max"},
    },
    "bedrock-responses": {
        "off": {},
        "low": {"reasoning": {"effort": "low", "summary": "detailed"}},
        "medium": {"reasoning": {"effort": "medium", "summary": "detailed"}},
        "high": {"reasoning": {"effort": "high", "summary": "detailed"}},
        "xhigh": {"reasoning": {"effort": "xhigh", "summary": "detailed"}},
        "max": {"reasoning": {"effort": "max", "summary": "detailed"}},
    },
    "bedrock-chat-effort": {
        "off": {},
        "low": {"reasoning_effort": "low"},
        "medium": {"reasoning_effort": "medium"},
        "high": {"reasoning_effort": "high"},
        "xhigh": {"reasoning_effort": "xhigh"},
        "max": {"reasoning_effort": "max"},
    },
    "bedrock-converse-effort": {
        "off": {},
        "low": {"additionalModelRequestFields": {"reasoning_effort": "low"}},
        "medium": {"additionalModelRequestFields": {"reasoning_effort": "medium"}},
        "high": {"additionalModelRequestFields": {"reasoning_effort": "high"}},
    },
    "bedrock-converse-reasoning": {
        "off": {},
        "low": {"additionalModelRequestFields": {"reasoning": {"effort": "low"}}},
        "medium": {"additionalModelRequestFields": {"reasoning": {"effort": "medium"}}},
        "high": {"additionalModelRequestFields": {"reasoning": {"effort": "high"}}},
        "xhigh": {"additionalModelRequestFields": {"reasoning": {"effort": "xhigh"}}},
        "max": {"additionalModelRequestFields": {"reasoning": {"effort": "max"}}},
    },
    "bedrock-converse-nova": {
        "off": {},
        "low": {
            "additionalModelRequestFields": {
                "reasoningConfig": {"type": "enabled", "maxReasoningEffort": "low"}
            }
        },
        "medium": {
            "additionalModelRequestFields": {
                "reasoningConfig": {"type": "enabled", "maxReasoningEffort": "medium"}
            }
        },
        "high": {
            "additionalModelRequestFields": {
                "reasoningConfig": {"type": "enabled", "maxReasoningEffort": "high"}
            }
        },
    },
    "bedrock-converse-thinking": {
        "off": {},
        "low": {
            "additionalModelRequestFields": {
                "thinking": {"type": "enabled", "budget_tokens": 1024}
            }
        },
        "medium": {
            "additionalModelRequestFields": {
                "thinking": {"type": "enabled", "budget_tokens": 2048}
            }
        },
        "high": {
            "additionalModelRequestFields": {
                "thinking": {"type": "enabled", "budget_tokens": 4096}
            }
        },
        "xhigh": {
            "additionalModelRequestFields": {
                "thinking": {"type": "enabled", "budget_tokens": 8192}
            }
        },
        "max": {
            "additionalModelRequestFields": {
                "thinking": {"type": "enabled", "budget_tokens": 16384}
            }
        },
    },
}


def _claude_expected_shape(model_id: str) -> str:
    if any(family in model_id for family in _ADAPTIVE_CLAUDE_FAMILIES):
        return "claude-adaptive"
    if any(family in model_id for family in _BUDGET_CLAUDE_FAMILIES):
        return "claude-budget"
    pytest.fail(
        f"Unclassified Claude model {model_id!r}; pin it in _ADAPTIVE_CLAUDE_FAMILIES or _BUDGET_CLAUDE_FAMILIES"
    )


def _expected_shape(provider: str, model_id: str) -> str:
    _, _, model_name = model_id.partition("/")
    if routes_to_claude(model_id):
        return _claude_expected_shape(model_id)
    match provider:
        case "openai":
            return "openai-responses"
        case "mistral" | "azure_ai":
            return "chat-effort"
        case "gemini":
            return (
                "gemini-budget"
                if model_name in _GEMINI_BUDGET_MODELS
                else "gemini-level"
            )
        case "vertex_ai":
            return (
                "gemini-level"
                if model_name.startswith(("gemini-", "gemma-"))
                else "chat-effort"
            )
        case "azure_openai":
            return (
                "openai-responses"
                if model_name in _AZURE_OPENAI_RESPONSES_MODELS
                else "chat-effort"
            )
        case "bedrock":
            if model_name in _BEDROCK_RESPONSES_MODELS:
                return "bedrock-responses"
            if model_name.startswith(_BEDROCK_CHAT_EFFORT_PREFIXES):
                return "bedrock-chat-effort"
            if model_name in _BEDROCK_CONVERSE_REASONING_MODELS:
                return "bedrock-converse-reasoning"
            if model_name in _BEDROCK_CONVERSE_NOVA_MODELS:
                return "bedrock-converse-nova"
            if model_name.startswith(_BEDROCK_CONVERSE_EFFORT_PREFIXES):
                return "bedrock-converse-effort"
            if model_name.startswith(_BEDROCK_CONVERSE_THINKING_PREFIXES):
                return "bedrock-converse-thinking"
            pytest.fail(
                f"Unclassified Bedrock model {model_id!r}; pin its expected wire shape"
            )
        case _:
            pytest.fail(f"Unhandled provider {provider!r} for {model_id!r}")


def _assert_no_foreign_reasoning_fields(
    body: dict[str, Any], *, provider: str, model_id: str, level: str
) -> None:
    allowed = _PROVIDER_OWNED_KEYS[provider]
    leaked = sorted((_ALL_REASONING_KEYS - allowed) & body.keys())
    assert not leaked, (
        f"{model_id} at {level!r} leaked foreign reasoning fields: {leaked}"
    )


def _assert_provider_payloads(
    *,
    provider: str,
    model_id: str,
    supports_reasoning: bool,
    payloads: dict[str, dict[str, Any]],
) -> None:
    if not supports_reasoning:
        for level, body in payloads.items():
            leaked = sorted(_ALL_REASONING_KEYS & body.keys())
            assert not leaked, (
                f"Non-reasoning {model_id} at {level!r} emitted reasoning fields: {leaked}"
            )
        return
    shape = _expected_shape(provider, model_id)
    expected_by_level = _EXPECTED_REASONING_FIELDS[shape]
    for level, body in payloads.items():
        _assert_no_foreign_reasoning_fields(
            body, provider=provider, model_id=model_id, level=level
        )
        assert reasoning_fields({"body": body}) == expected_by_level[level], (
            f"{model_id} ({shape}) at {level!r} emitted unexpected reasoning fields"
        )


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
    ("azure_model_id", "level", "expected_effort"),
    [
        ("gpt-5.5", ReasoningLevel.OFF, "none"),
        ("gpt-5.5", ReasoningLevel.LOW, "low"),
        ("gpt-5.5", ReasoningLevel.MEDIUM, "medium"),
        ("gpt-5.5", ReasoningLevel.HIGH, "high"),
        ("gpt-5.5", ReasoningLevel.XHIGH, "xhigh"),
        # Off-only base model matched via AZURE_MODEL_ID_METADATA_KEY emits no effort.
        ("gpt-4.1", ReasoningLevel.HIGH, None),
    ],
)
async def test_azure_openai_custom_deployment_delivers_base_model_levels(
    azure_model_id: str,
    level: ReasoningLevel,
    expected_effort: str | None,
    litellm_router: Router,
    upstream_requests: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Custom Azure deployment names resolve effort support from AZURE_MODEL_ID."""
    route_model = get_litellm_route_model(
        model_provider="azure_openai", model_name="custom-prod-deploy"
    )
    body = await _deliver_level(
        monkeypatch=monkeypatch,
        upstream_requests=upstream_requests,
        litellm_router=litellm_router,
        provider="azure_openai",
        model_name="custom-prod-deploy",
        level=level,
        inbound_body=_adaptive_body(route_model),
        credentials={
            "AZURE_DEPLOYMENT_NAME": "my-custom-deploy",
            "AZURE_MODEL_ID": azure_model_id,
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
    root_config = (
        SandboxAgentConfig(model_name=root_model, model_provider=root_provider)
        if root_level is None
        else SandboxAgentConfig(
            model_name=root_model,
            model_provider=root_provider,
            reasoning_effort=root_level,
        )
    )
    sub_config = (
        SandboxAgentConfig(model_name=sub_model, model_provider=sub_provider)
        if sub_level is None
        else SandboxAgentConfig(
            model_name=sub_model,
            model_provider=sub_provider,
            reasoning_effort=sub_level,
        )
    )
    plan = build_llm_routing_plan(
        root_config,
        [
            SandboxSubagentConfig(
                alias="child",
                description="Synthetic child",
                prompt="Synthetic prompt",
                model_route=sub_route_model,
                config=sub_config,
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
