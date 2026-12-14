"""Each reasoning effort level reaches the upstream as its provider's own parameter.

Claude Code requests pass through the host LLM proxy, then either Tracecat's
LiteLLM gateway (managed) or an Anthropic-compatible upstream (passthrough).
Requests start in the shapes the bundled CLI sends to an Anthropic-compatible
URL; the upstream request is read off LiteLLM's HTTP client, so no provider is
called.
"""

from typing import Any

import litellm
import orjson
import pytest
from claude_agent_sdk import ClaudeAgentOptions
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport
from litellm.llms.anthropic.messages.adapters.transformation import (
    LiteLLMAnthropicMessagesAdapter,
)
from litellm.router import Router

from tests.unit._reasoning_delivery_harness import (
    BEDROCK_CLAUDE,
    cli_request,
    gateway_upstream,
    litellm_router,
    proxy_forwarded,
    reasoning_fields,
    upstream_requests,
)
from tracecat.agent.catalog.bundled import read_platform_catalog_document
from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.reasoning import (
    read_reasoning_levels,
    resolve_reasoning_effort,
    routes_to_claude,
)
from tracecat.agent.catalog.types import CatalogModelFacts
from tracecat.agent.common.types import SandboxAgentConfig, SandboxSubagentConfig
from tracecat.agent.executor.activity import _config_with_catalog_facts
from tracecat.agent.gateway_reasoning import send_reasoning_level_as_provider_parameter
from tracecat.agent.llm_routing import get_litellm_route_model
from tracecat.agent.runtime.claude_code.reasoning import (
    claude_code_reasoning_levels,
    claude_code_reasoning_options,
)
from tracecat.agent.sandbox.llm_proxy import (
    LLMRoute,
    build_llm_routing_plan,
)
from tracecat.agent.sandbox.llm_reasoning import (
    with_gateway_reasoning_level,
    with_reasoning_level,
)

__all__ = ["litellm_router", "upstream_requests"]

_MANAGED_CASES = [
    # (provider, model, extra credentials, level, upstream reasoning fields)
    pytest.param("openai", "gpt-5.4", None, ReasoningLevel.LOW, {"reasoning": {"effort": "low", "summary": "detailed"}}, id="openai-low"),
    pytest.param("openai", "gpt-5", None, ReasoningLevel.MINIMAL, {"reasoning": {"effort": "minimal", "summary": "detailed"}}, id="openai-minimal"),
    pytest.param("openai", "gpt-5.4", None, ReasoningLevel.OFF, {"reasoning": {"effort": "none", "summary": "detailed"}}, id="openai-off"),
    pytest.param("gemini", "gemini-2.5-flash", None, ReasoningLevel.MEDIUM, {"thinkingConfig": {"thinkingBudget": 2048, "includeThoughts": True}}, id="gemini-budget-medium"),
    pytest.param("gemini", "gemini-2.5-flash", None, ReasoningLevel.OFF, {"thinkingConfig": {"thinkingBudget": 0, "includeThoughts": False}}, id="gemini-off"),
    pytest.param("gemini", "gemini-3-flash-preview", None, ReasoningLevel.LOW, {"thinkingConfig": {"thinkingLevel": "low", "includeThoughts": True}}, id="gemini-level-low"),
    pytest.param("vertex_ai", "gemini-2.5-flash", {"VERTEX_AI_MODEL": "gemini-2.5-flash"}, ReasoningLevel.LOW, {"thinkingConfig": {"thinkingBudget": 1024, "includeThoughts": True}}, id="vertex-gemini-low"),
    pytest.param("mistral", "mistral-small-latest", None, ReasoningLevel.HIGH, {"reasoning_effort": "high"}, id="mistral-high"),
    pytest.param("mistral", "mistral-small-latest", None, ReasoningLevel.OFF, {"reasoning_effort": "none"}, id="mistral-off"),
    pytest.param("mistral", "codestral-latest", None, ReasoningLevel.HIGH, {}, id="mistral-non-reasoning-high"),
    pytest.param("mistral", "magistral-medium-latest", None, ReasoningLevel.OFF, {}, id="mistral-magistral-off"),
    pytest.param("mistral", "mistral-medium-2508", None, ReasoningLevel.HIGH, {"reasoning_effort": "high"}, id="mistral-unmapped-high"),
    pytest.param("mistral", "mistral-medium-2508", None, ReasoningLevel.OFF, {"reasoning_effort": "none"}, id="mistral-unmapped-off"),
    pytest.param("azure_openai", "gpt-5", {"AZURE_DEPLOYMENT_NAME": "gpt-5"}, ReasoningLevel.LOW, {"reasoning_effort": "low"}, id="azure-openai-low"),
    pytest.param("azure_openai", "gpt-5.2", {"AZURE_DEPLOYMENT_NAME": "gpt-5.2"}, ReasoningLevel.OFF, {"reasoning_effort": "none"}, id="azure-openai-off"),
    pytest.param("azure_openai", "gpt-5", {"AZURE_DEPLOYMENT_NAME": "gpt-5"}, ReasoningLevel.OFF, {}, id="azure-openai-off-rejected"),
    # LiteLLM looks the model up by deployment name; the stored model ID resolves it.
    pytest.param("azure_openai", "custom-prod-gpt54", {"AZURE_DEPLOYMENT_NAME": "my-custom-prod-deployment", "AZURE_MODEL_ID": "gpt-5.4"}, ReasoningLevel.OFF, {"reasoning_effort": "none"}, id="azure-openai-resolved-custom-deployment-off"),
    pytest.param("bedrock", "openai.gpt-oss-120b-1:0", {"AWS_MODEL_ID": "openai.gpt-oss-120b-1:0"}, ReasoningLevel.LOW, {"additionalModelRequestFields": {"reasoning_effort": "low"}}, id="bedrock-gpt-oss-low"),
    pytest.param("bedrock", "amazon.nova-2-lite-v1:0", {"AWS_MODEL_ID": "amazon.nova-2-lite-v1:0"}, ReasoningLevel.LOW, {"additionalModelRequestFields": {"reasoningConfig": {"type": "enabled", "maxReasoningEffort": "low"}}}, id="bedrock-nova-low"),
    pytest.param("bedrock", "amazon.nova-2-lite-v1:0", {"AWS_MODEL_ID": "amazon.nova-2-lite-v1:0"}, ReasoningLevel.OFF, {}, id="bedrock-nova-off"),
    pytest.param("bedrock", "amazon.nova-2-lite-v1:0", {"AWS_MODEL_ID": "amazon.nova-2-lite-v1:0"}, ReasoningLevel.MINIMAL, {"additionalModelRequestFields": {"reasoningConfig": {"type": "enabled", "maxReasoningEffort": "low"}}}, id="bedrock-nova-minimal"),
    pytest.param("bedrock", "us.deepseek.r1-v1:0", {"AWS_MODEL_ID": "us.deepseek.r1-v1:0"}, ReasoningLevel.HIGH, {}, id="bedrock-deepseek-high"),
    pytest.param("bedrock", "prod-nova-profile", {"AWS_INFERENCE_PROFILE_ID": "arn:aws:bedrock:us-east-1:000000000000:application-inference-profile/synthetic-nova", "AWS_FOUNDATION_MODEL_ID": "amazon.nova-2-lite-v1:0"}, ReasoningLevel.LOW, {"additionalModelRequestFields": {"reasoningConfig": {"type": "enabled", "maxReasoningEffort": "low"}}}, id="bedrock-app-profile-arn-nova-low"),
    pytest.param("openrouter", "synthetic/unmapped-model", None, ReasoningLevel.MAX, {"reasoning": {"effort": "max"}}, id="openrouter-unmapped-max"),
    pytest.param("openrouter", "google/gemini-2.5-pro", None, ReasoningLevel.OFF, {"reasoning": {"effort": "none"}}, id="openrouter-off"),
    pytest.param("ollama", "gpt-oss:20b", None, ReasoningLevel.LOW, {"think": "low"}, id="ollama-low"),
    pytest.param("ollama", "gpt-oss:20b", None, ReasoningLevel.XHIGH, {"think": "high"}, id="ollama-gpt-oss-xhigh"),
    pytest.param("ollama", "gpt-oss:20b", None, ReasoningLevel.OFF, {"think": False}, id="ollama-gpt-oss-off"),
    pytest.param("ollama", "qwen3:8b", None, ReasoningLevel.MINIMAL, {"think": True}, id="ollama-minimal"),
    pytest.param("ollama", "qwen3:8b", None, ReasoningLevel.OFF, {"think": False}, id="ollama-off"),
    pytest.param("vllm", "synthetic/reasoner", None, ReasoningLevel.LOW, {"reasoning_effort": "low"}, id="vllm-low"),
    pytest.param("litellm", "gpt-5", None, ReasoningLevel.MINIMAL, {"reasoning_effort": "minimal"}, id="litellm-minimal"),
    pytest.param("custom-model-provider", "synthetic-model", None, ReasoningLevel.OFF, {"reasoning_effort": "none"}, id="custom-off"),
    pytest.param("anthropic", "claude-sonnet-4-6", None, ReasoningLevel.LOW, {"thinking": {"type": "adaptive", "display": "summarized"}, "output_config": {"effort": "low"}}, id="anthropic-low"),
    pytest.param("anthropic", "claude-haiku-4-5", None, ReasoningLevel.MEDIUM, {"thinking": {"type": "enabled", "budget_tokens": 2048, "display": "summarized"}}, id="anthropic-budget-medium"),
    pytest.param("bedrock", "us.anthropic.claude-sonnet-4-6", BEDROCK_CLAUDE, ReasoningLevel.LOW, {"thinking": {"type": "adaptive", "display": "summarized"}, "output_config": {"effort": "low"}}, id="bedrock-claude-low"),
    pytest.param("bedrock", "us.anthropic.claude-sonnet-4-6", BEDROCK_CLAUDE, ReasoningLevel.OFF, {"thinking": {"type": "disabled"}}, id="bedrock-claude-off"),
    pytest.param("bedrock", "us.anthropic.claude-sonnet-4-6", {**BEDROCK_CLAUDE, "AWS_BEDROCK_USE_CONVERSE": "true"}, ReasoningLevel.LOW, {"additionalModelRequestFields": {"thinking": {"type": "adaptive", "display": "omitted"}, "output_config": {"effort": "low"}}}, id="bedrock-converse-claude-low"),
    pytest.param("vertex_ai", "claude-sonnet-4-6", {"VERTEX_AI_MODEL": "claude-sonnet-4-6"}, ReasoningLevel.MEDIUM, {"thinking": {"type": "adaptive", "display": "summarized"}, "output_config": {"effort": "medium"}}, id="vertex-claude-medium"),
    pytest.param("azure_ai", "claude-sonnet-4-6", {"AZURE_AI_MODEL_NAME": "claude-sonnet-4-6"}, ReasoningLevel.LOW, {"thinking": {"type": "adaptive", "display": "summarized"}, "output_config": {"effort": "low"}}, id="azure-ai-claude-low"),
    pytest.param("openrouter", "anthropic/claude-sonnet-4.6", None, ReasoningLevel.LOW, {"reasoning_effort": "low", "thinking": {"type": "adaptive", "display": "omitted"}}, id="openrouter-claude-low"),
    # A runtime without per-model effort knowledge sends every model a budget.
    pytest.param("gemini", "gemini-3-pro-preview", None, ReasoningLevel.LOW, {"thinkingConfig": {"thinkingLevel": "low", "includeThoughts": True}}, id="budget-gemini-3-low"),
    pytest.param("bedrock", "us.anthropic.claude-sonnet-4-6", BEDROCK_CLAUDE, ReasoningLevel.LOW, {"thinking": {"type": "adaptive", "display": "summarized"}, "output_config": {"effort": "low"}}, id="budget-bedrock-claude-low"),
    # A catalog row without levels lets an agent pick minimal; Claude sends low.
    pytest.param("bedrock", "us.anthropic.claude-sonnet-4-6", BEDROCK_CLAUDE, ReasoningLevel.MINIMAL, {"thinking": {"type": "adaptive", "display": "summarized"}, "output_config": {"effort": "low"}}, id="minimal-bedrock-claude-as-low"),
]  # fmt: skip


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("provider", "model_name", "credentials", "level", "expected"), _MANAGED_CASES
)
async def test_gateway_sends_level_as_provider_parameter(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    litellm_router: Router,
    upstream_requests: list[dict],
    provider: str,
    model_name: str,
    credentials: dict[str, str] | None,
    level: ReasoningLevel,
    expected: dict[str, Any],
) -> None:
    managed_route = build_llm_routing_plan(
        SandboxAgentConfig(model_name=model_name, model_provider=provider)
    ).managed_route
    case_id = request.node.callspec.id
    if case_id.startswith("budget-"):
        incoming: dict[str, Any] = {
            "model": get_litellm_route_model(
                model_provider=provider, model_name=model_name
            ),
            "max_tokens": 32000,
            "messages": [{"role": "user", "content": "hi"}],
            "thinking": {
                "type": "enabled",
                "budget_tokens": 16384,
                "display": "summarized",
            },
        }
    else:
        cli_level = (
            ReasoningLevel.LOW if case_id == "minimal-bedrock-claude-as-low" else level
        )
        incoming = cli_request(provider, model_name, cli_level)
    body = proxy_forwarded(managed_route, incoming, level)

    upstream = await gateway_upstream(
        monkeypatch,
        upstream_requests,
        router=litellm_router,
        provider=provider,
        model_name=model_name,
        body=body,
        credentials=credentials,
    )

    assert reasoning_fields(upstream) == expected


@pytest.mark.parametrize(
    "provider", ["ollama", "vllm", "litellm", "openrouter", "custom-model-provider"]
)
@pytest.mark.parametrize(
    ("level", "thinking", "output_config"),
    [
        (ReasoningLevel.LOW, {"type": "adaptive", "display": "omitted"}, {"effort": "low"}),
        (ReasoningLevel.MAX, {"type": "adaptive", "display": "omitted"}, {"effort": "max"}),
        # Anthropic efforts start at low, so minimal is sent as low.
        (ReasoningLevel.MINIMAL, {"type": "adaptive", "display": "omitted"}, {"effort": "low"}),
        (ReasoningLevel.OFF, {"type": "disabled"}, None),
    ],
)  # fmt: skip
def test_passthrough_sends_level_in_anthropic_fields(
    provider: str,
    level: ReasoningLevel,
    thinking: dict[str, str],
    output_config: dict[str, str] | None,
) -> None:
    # Ollama, vLLM, OpenRouter and LiteLLM read thinking and output_config.effort.
    route = LLMRoute(base_url="https://upstream.synthetic", model_provider=provider)

    body = proxy_forwarded(
        route, cli_request(provider, "synthetic-model", level), level
    )

    assert body["thinking"] == thinking
    assert body.get("output_config") == output_config
    assert "reasoning_effort" not in body


@pytest.mark.parametrize(
    ("level", "budget_tokens"),
    [(ReasoningLevel.LOW, 1024), (ReasoningLevel.MEDIUM, 2048), (ReasoningLevel.HIGH, 4096)],
)  # fmt: skip
def test_passthrough_sends_level_as_budget_to_budget_claude_models(
    level: ReasoningLevel, budget_tokens: int
) -> None:
    route = LLMRoute(base_url="https://upstream.synthetic", model_provider="litellm")

    body = proxy_forwarded(
        route, cli_request("litellm", "claude-haiku-4-5", level), level
    )

    assert body["thinking"] == {
        "type": "enabled",
        "budget_tokens": budget_tokens,
        "display": "omitted",
    }
    assert "output_config" not in body


@pytest.mark.parametrize(
    ("max_tokens", "thinking"),
    [
        (32_000, {"type": "enabled", "budget_tokens": 4096}),
        (2_048, {"type": "enabled", "budget_tokens": 2047}),
        (1_025, {"type": "enabled", "budget_tokens": 1024}),
        # No budget of at least 1,024 fits below these output limits.
        (1_024, {"type": "disabled"}),
        (1, {"type": "disabled"}),
    ],
)
def test_thinking_budget_stays_within_the_output_limit(
    max_tokens: int, thinking: dict[str, object]
) -> None:
    body = with_reasoning_level(
        {
            "max_tokens": max_tokens,
            "thinking": {"type": "enabled", "budget_tokens": 1024},
        },
        ReasoningLevel.HIGH,
        provider="anthropic",
        model="claude-haiku-4-5",
    )

    assert body["thinking"] == thinking


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("upstream_provider", "upstream_model", "expected"),
    [
        ("openai", "gpt-5.4", {"reasoning": {"effort": "low", "summary": "detailed"}}),
        (
            "gemini",
            "gemini-2.5-flash",
            {"thinkingConfig": {"thinkingBudget": 1024, "includeThoughts": True}},
        ),
    ],
)
async def test_litellm_passthrough_upstream_reads_the_level(
    monkeypatch: pytest.MonkeyPatch,
    litellm_router: Router,
    upstream_requests: list[dict],
    upstream_provider: str,
    upstream_model: str,
    expected: dict[str, Any],
) -> None:
    # A LiteLLM proxy behind passthrough runs the same Messages bridge.
    route = LLMRoute(base_url="https://upstream.synthetic", model_provider="litellm")
    body = proxy_forwarded(
        route,
        cli_request("litellm", upstream_model, ReasoningLevel.LOW),
        ReasoningLevel.LOW,
    )
    body["model"] = f"{upstream_provider}/{upstream_model}"

    with pytest.raises(Exception):  # noqa: B017 - every upstream answers 400
        await litellm_router.aanthropic_messages(**body, api_key="synthetic-key")

    [upstream] = upstream_requests
    assert reasoning_fields(upstream) == expected


def _subagent(
    alias: str, model_route: str, model_name: str, level: ReasoningLevel | None
) -> SandboxSubagentConfig:
    return SandboxSubagentConfig(
        alias=alias,
        description="Synthetic child",
        prompt="Synthetic prompt",
        model_route=model_route,
        config=SandboxAgentConfig(
            model_name=model_name, model_provider="openai", reasoning_effort=level
        ),
        mcp_auth_token="synthetic-token",
    )


def test_routing_plan_keys_each_agent_level_by_its_request_model() -> None:
    plan = build_llm_routing_plan(
        SandboxAgentConfig(model_name="gpt-5", model_provider="openai"),
        [
            _subagent("child", "openai/gpt-5::tracecat-subagent::child", "gpt-5", ReasoningLevel.HIGH),
            _subagent("other", "openai/gpt-5.1", "gpt-5.1", ReasoningLevel.LOW),
            _subagent("unset", "openai/gpt-5.2", "gpt-5.2", None),
            # Conflicting levels on one route leave the runtime's fields as sent.
            _subagent("same", "openai/gpt-5.1", "gpt-5.1", ReasoningLevel.HIGH),
        ],
    )  # fmt: skip

    assert plan.reasoning_for("openai/gpt-5") == ReasoningLevel.MEDIUM
    assert (
        plan.reasoning_for("openai/gpt-5::tracecat-subagent::child")
        == ReasoningLevel.HIGH
    )
    assert plan.reasoning_for("openai/gpt-5.1") is None
    assert plan.reasoning_for("openai/gpt-5.2") == ReasoningLevel.MEDIUM
    assert plan.reasoning_for("unknown") is None


def test_off_only_claude_model_sends_no_thinking_parameter() -> None:
    off_only = CatalogModelFacts(reasoning_levels=(ReasoningLevel.OFF,))
    config = _config_with_catalog_facts(
        SandboxAgentConfig(model_name="claude-3-5-haiku", model_provider="anthropic"),
        off_only,
    )
    assert config.reasoning_effort == ReasoningLevel.OFF
    body = {
        "model": "anthropic/claude-3-5-haiku",
        "max_tokens": 8192,
        "thinking": {"type": "disabled"},
        "output_config": {"effort": "medium"},
    }
    forwarded = proxy_forwarded(
        build_llm_routing_plan(config).managed_route, body, config.reasoning_effort
    )
    send_reasoning_level_as_provider_parameter(
        forwarded, "anthropic", model_facts=off_only
    )

    assert reasoning_fields({"body": forwarded}) == {}


@pytest.mark.parametrize(
    "route",
    [
        LLMRoute(
            base_url="https://gateway.synthetic",
            model_provider="anthropic",
            mode="managed",
        ),
        LLMRoute(base_url="https://upstream.synthetic", model_provider="anthropic"),
    ],
)
def test_no_level_leaves_the_request_body_untouched(route: LLMRoute) -> None:
    # The CLI's own default thinking fields reach the upstream as it sent them.
    body = {
        "model": "anthropic/claude-sonnet-4-5",
        "max_tokens": 32000,
        "messages": [{"role": "user", "content": "hi"}],
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": "high"},
    }
    raw = orjson.dumps(body)

    request = route.prepare_forward_request(
        path="/v1/messages",
        headers={"Content-Type": "application/json"},
        body=raw,
        data=body,
        reasoning=None,
    )

    assert request.body == raw


_DEFAULT_MEDIUM_CASES = [
    # (provider, model, extra credentials, upstream reasoning fields)
    pytest.param("openai", "gpt-5.4", None, {"reasoning": {"effort": "medium", "summary": "detailed"}}, id="openai"),
    # Mistral reasoning is binary (none / high), so LiteLLM maps medium to high.
    pytest.param("mistral", "mistral-small-latest", None, {"reasoning_effort": "high"}, id="mistral"),
    pytest.param("mistral", "codestral-latest", None, {}, id="mistral-off-only-no-thinking"),
    pytest.param("anthropic", "claude-sonnet-4-6", None, {"thinking": {"type": "adaptive", "display": "summarized"}, "output_config": {"effort": "medium"}}, id="anthropic"),
]  # fmt: skip


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("provider", "model_name", "credentials", "expected"), _DEFAULT_MEDIUM_CASES
)
async def test_unset_agent_defaults_to_medium_and_keeps_off_only_off(
    monkeypatch: pytest.MonkeyPatch,
    litellm_router: Router,
    upstream_requests: list[dict],
    provider: str,
    model_name: str,
    credentials: dict[str, str] | None,
    expected: dict[str, Any],
) -> None:
    config = SandboxAgentConfig(model_name=model_name, model_provider=provider)
    plan = build_llm_routing_plan(config)
    cli_body = cli_request(provider, model_name, config.reasoning_effort)
    body = proxy_forwarded(
        plan.managed_route, cli_body, plan.reasoning_for(cli_body["model"])
    )

    upstream = await gateway_upstream(
        monkeypatch,
        upstream_requests,
        router=litellm_router,
        provider=provider,
        model_name=model_name,
        body=body,
        credentials=credentials,
    )

    assert reasoning_fields(upstream) == expected


def _platform_models(provider: str) -> list[dict[str, Any]]:
    """The platform catalog rows of ``provider``."""
    models = read_platform_catalog_document().get("models")
    assert isinstance(models, list)
    return [model for model in models if model["model_provider"] == provider]


def _platform_levels(provider: str) -> list[tuple[str, ReasoningLevel]]:
    """Every (model, level) a platform reasoning model of ``provider`` supports."""
    cases: list[tuple[str, ReasoningLevel]] = []
    for model in _platform_models(provider):
        levels = read_reasoning_levels(model["metadata"]) or ()
        if set(levels) <= {ReasoningLevel.OFF}:
            continue
        cases.extend((model["model_name"], level) for level in levels)
    assert cases
    return cases


@pytest.mark.parametrize(
    "model", _platform_models("mistral"), ids=lambda model: model["model_name"]
)
def test_mistral_reasoning_rows_match_litellm(model: dict[str, Any]) -> None:
    # The gateway sends Mistral effort only to models LiteLLM's map lists as reasoning.
    levels = read_reasoning_levels(model["metadata"]) or ()
    assert litellm.supports_reasoning(model["model_name"], "mistral") == (
        not set(levels) <= {ReasoningLevel.OFF}
    )


@pytest.mark.parametrize(
    ("model_name", "level"),
    [
        *_platform_levels("anthropic"),
        pytest.param("claude-sonnet-4-5", None, id="no-level"),
    ],
)
def test_anthropic_models_send_cli_thinking_flags(
    model_name: str, level: ReasoningLevel | None
) -> None:
    resolved = resolve_reasoning_effort(
        level
        if level is not None
        else SandboxAgentConfig.model_validate(
            {
                "model_provider": "anthropic",
                "model_name": model_name,
                "reasoning_effort": None,
            }
        ).reasoning_effort,
        None,
        runtime_supported=claude_code_reasoning_levels(
            model_provider="anthropic", model_name=model_name
        ),
    )
    options = claude_code_reasoning_options(
        resolved, model_provider="anthropic", model_name=model_name
    )

    args = SubprocessCLITransport(
        prompt="hi",
        options=ClaudeAgentOptions(
            thinking=options.thinking, effort=options.effort, cli_path="claude"
        ),
    )._build_command()

    # The proxy restates each level's budget; ``--effort`` carries the level.
    flags = (
        ["--thinking", "disabled"]
        if level is ReasoningLevel.OFF
        else ["--max-thinking-tokens", "1024", "--effort", resolved.value]
    )
    start = args.index(flags[0])
    assert args[start : start + len(flags)] == flags
    if level is ReasoningLevel.OFF:
        assert "--effort" not in args


_SYNTHETIC_PROFILE_ARN = (
    "arn:aws:bedrock:us-east-1:000000000000:application-inference-profile/synthetic"
)


@pytest.mark.parametrize(
    ("provider", "model_name", "allows_minimal"),
    [
        ("bedrock", "us.anthropic.claude-sonnet-4-5", False),
        ("bedrock", _SYNTHETIC_PROFILE_ARN, False),
        ("openai", "gpt-5", True),
    ],
)
def test_claude_models_cannot_send_minimal(
    provider: str, model_name: str, allows_minimal: bool
) -> None:
    assert (
        ReasoningLevel.MINIMAL
        in claude_code_reasoning_levels(model_provider=provider, model_name=model_name)
    ) is allows_minimal


@pytest.mark.parametrize(
    "model",
    [
        f"bedrock/{_SYNTHETIC_PROFILE_ARN}",
        "bedrock/us.anthropic.claude-sonnet-4-5",
        "anthropic/claude-opus-4-6",
        "openai/gpt-5",
        "bedrock/arn:aws:sagemaker:us-east-1:000000000000:endpoint/my-bedrock-model",
    ],
)
def test_claude_route_check_matches_litellm(model: str) -> None:
    adapter = LiteLLMAnthropicMessagesAdapter
    assert routes_to_claude(model) == (
        adapter.is_anthropic_claude_model(model) or adapter.is_bedrock_arn_model(model)
    )


@pytest.mark.parametrize(
    "model",
    [
        "bedrock/arn:aws:bedrock:us-east-1::foundation-model/amazon.nova-pro-v1:0",
        "bedrock/arn:aws:bedrock:us-east-1:000000000000:inference-profile/us.amazon.nova-2-lite-v1:0",
        "bedrock/arn:aws:bedrock:us-west-2::foundation-model/openai.gpt-oss-120b-1:0",
    ],
)
def test_bedrock_arn_naming_another_model_is_not_claude(model: str) -> None:
    # LiteLLM counts every Bedrock ARN as Claude; one that names its model need not.
    assert LiteLLMAnthropicMessagesAdapter.is_bedrock_arn_model(model)
    assert not routes_to_claude(model)


@pytest.mark.parametrize(
    ("provider", "model", "level", "extra_fields"),
    [
        pytest.param(
            "anthropic",
            "claude-opus-4-7",
            ReasoningLevel.LOW,
            {"temperature": 0},
            id="omitted-thinking-with-temperature",
        ),
        pytest.param(
            "openai",
            "gpt-5",
            ReasoningLevel.HIGH,
            {"thinking": {"type": "disabled"}},
            id="explicit-disabled-thinking",
        ),
        pytest.param(
            "openai",
            "gpt-5",
            ReasoningLevel.HIGH,
            {"tool_choice": {"type": "tool", "name": "web_search"}},
            id="forced-tool-without-thinking",
        ),
        pytest.param(
            "openai",
            "gpt-5",
            ReasoningLevel.HIGH,
            {"tool_choice": {"type": "any"}},
            id="forced-any-tool-without-thinking",
        ),
    ],
)
def test_with_reasoning_level_leaves_non_thinking_side_requests_untouched(
    provider: str,
    model: str,
    level: ReasoningLevel,
    extra_fields: dict[str, Any],
) -> None:
    body: dict[str, Any] = {
        "model": f"{provider}/{model}",
        "max_tokens": 32000,
        "messages": [{"role": "user", "content": "hi"}],
        **extra_fields,
    }
    assert with_gateway_reasoning_level(body, level) == body
    assert with_reasoning_level(body, level, provider=provider, model=model) == body
