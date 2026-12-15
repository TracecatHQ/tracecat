"""Each reasoning effort level reaches the upstream as its provider's own parameter.

Claude Code requests pass through the host LLM proxy, then either Tracecat's
LiteLLM gateway (managed) or an Anthropic-compatible upstream (passthrough).
Requests start in the shapes the bundled CLI sends to an Anthropic-compatible
URL; the upstream request is read off LiteLLM's HTTP client, so no provider is
called.
"""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import httpx
import litellm
import orjson
import pytest
import yaml
from aiohttp import web
from claude_agent_sdk import ClaudeAgentOptions
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from litellm.caching.dual_cache import DualCache
from litellm.llms.anthropic.messages.adapters.transformation import (
    LiteLLMAnthropicMessagesAdapter,
)
from litellm.llms.vertex_ai.vertex_llm_base import VertexBase
from litellm.proxy._types import UserAPIKeyAuth
from litellm.router import Router

from tracecat.agent.catalog.bundled import read_platform_catalog_document
from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.reasoning import (
    read_reasoning_levels,
    reads_anthropic_thinking,
    resolve_reasoning_effort,
    routes_to_claude,
)
from tracecat.agent.catalog.types import CatalogModelFacts
from tracecat.agent.common.types import SandboxAgentConfig, SandboxSubagentConfig
from tracecat.agent.gateway import TracecatCallbackHandler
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
    with_reasoning_level,
)

_LITELLM_CONFIG = yaml.safe_load(
    (
        Path(__file__).resolve().parents[2] / "tracecat/agent/litellm_config.yaml"
    ).read_text()
)

_CREDENTIALS: dict[str, dict[str, str]] = {
    "openai": {"OPENAI_API_KEY": "synthetic-key"},
    "anthropic": {"ANTHROPIC_API_KEY": "synthetic-key"},
    "gemini": {"GEMINI_API_KEY": "synthetic-key"},
    "mistral": {"MISTRAL_API_KEY": "synthetic-key"},
    "vertex_ai": {
        "GOOGLE_API_CREDENTIALS": "{}",
        "GOOGLE_CLOUD_PROJECT": "synthetic-project",
        "GOOGLE_CLOUD_LOCATION": "us-central1",
    },
    "bedrock": {
        "AWS_ACCESS_KEY_ID": "AKIDSYNTHETIC",
        "AWS_SECRET_ACCESS_KEY": "synthetic-secret",
        "AWS_REGION": "us-east-1",
    },
    "azure_openai": {
        "AZURE_API_BASE": "https://synthetic.openai.azure.com",
        "AZURE_API_VERSION": "2025-04-01-preview",
        "AZURE_API_KEY": "synthetic-key",
    },
    "azure_ai": {
        "AZURE_API_BASE": "https://synthetic.services.ai.azure.com",
        "AZURE_API_KEY": "synthetic-key",
    },
    "openrouter": {"OPENROUTER_API_KEY": "synthetic-key"},
    "ollama": {"OLLAMA_BASE_URL": "http://ollama.synthetic:11434"},
    "vllm": {"VLLM_BASE_URL": "http://vllm.synthetic/v1"},
    "litellm": {
        "LITELLM_BASE_URL": "http://litellm.synthetic",
        "LITELLM_PASSTHROUGH": "false",
    },
    "custom-model-provider": {
        "CUSTOM_MODEL_PROVIDER_BASE_URL": "http://custom.synthetic/v1"
    },
}

_BEDROCK_CLAUDE = {"AWS_MODEL_ID": "us.anthropic.claude-sonnet-4-6"}
# Claude models older than 4.6 take a thinking budget; the CLI sends no effort.
_BUDGET_CLAUDE_MODELS = ("claude-haiku-4-5",)


def _cli_request(provider: str, model_name: str, level: ReasoningLevel) -> dict:
    """The Messages body the bundled CLI sends for the runtime's options."""
    options = claude_code_reasoning_options(
        level, model_provider=provider, model_name=model_name
    )
    claude = reads_anthropic_thinking(model_provider=provider, model_name=model_name)
    body: dict[str, Any] = {
        "model": get_litellm_route_model(
            model_provider=provider, model_name=model_name
        ),
        "max_tokens": 32000,
        "messages": [{"role": "user", "content": "hi"}],
        # The CLI sends its default effort whenever it has none to send.
        "output_config": {"effort": options.effort or "high"},
    }
    match options.thinking:
        case {"type": "disabled"}:
            if claude:
                body["thinking"] = {"type": "disabled"}
        case {"type": "enabled"} if model_name.startswith(_BUDGET_CLAUDE_MODELS):
            body["thinking"] = {**options.thinking, "display": "omitted"}
            del body["output_config"]
        case _:
            body["thinking"] = {"type": "adaptive", "display": "omitted"}
    return body


def _proxy_forwarded(route: LLMRoute, body: dict, level: ReasoningLevel) -> dict:
    """The body the host LLM proxy forwards for an agent at ``level``."""
    request = route.prepare_forward_request(
        path="/v1/messages",
        headers={"Content-Type": "application/json"},
        body=orjson.dumps(body),
        data=body,
        reasoning=level,
    )
    return orjson.loads(request.body)


_SYNTHETIC_VERTEX_PRIVATE_KEY = (
    rsa.generate_private_key(public_exponent=65537, key_size=2048)
    .private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    .decode()
)


def _synthetic_vertex_credentials(token_uri: str) -> str:
    return orjson.dumps(
        {
            "type": "service_account",
            "project_id": "synthetic-project",
            "private_key_id": "synthetic-key-id",
            "private_key": _SYNTHETIC_VERTEX_PRIVATE_KEY,
            "client_email": "synthetic@synthetic-project.iam.gserviceaccount.com",
            "client_id": "1234567890",
            "token_uri": token_uri,
        }
    ).decode()


@pytest.fixture
async def upstream_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[list[dict]]:
    """Record each request LiteLLM sends upstream and answer it with a 400."""
    sent: list[dict] = []

    async def send(
        _client: httpx.AsyncClient, request: httpx.Request, **_: object
    ) -> httpx.Response:
        sent.append({"url": str(request.url), "body": orjson.loads(request.content)})
        return httpx.Response(
            400,
            json={"error": {"message": "captured", "type": "invalid_request_error"}},
            request=request,
        )

    async def loopback_handler(request: web.Request) -> web.Response:
        if request.path == "/token":
            return web.json_response(
                {"access_token": "synthetic-token", "expires_in": 3600}
            )
        sent.append(
            {"url": str(request.url), "body": orjson.loads(await request.read())}
        )
        return web.json_response(
            {"error": {"message": "captured", "type": "invalid_request_error"}},
            status=400,
        )

    def vertex_token(*_: object, **__: object) -> tuple[str, str]:
        return "synthetic-token", "synthetic-project"

    async def vertex_token_async(*_: object, **__: object) -> tuple[str, str]:
        return vertex_token()

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", loopback_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    assert runner.addresses
    port = runner.addresses[0][1]
    loopback_base = f"http://127.0.0.1:{port}"

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    monkeypatch.setattr(VertexBase, "_ensure_access_token", vertex_token)
    monkeypatch.setattr(VertexBase, "_ensure_access_token_async", vertex_token_async)
    monkeypatch.setitem(
        _CREDENTIALS,
        "vertex_ai",
        {
            **_CREDENTIALS["vertex_ai"],
            "GOOGLE_API_CREDENTIALS": _synthetic_vertex_credentials(
                f"{loopback_base}/token"
            ),
            "_LOOPBACK_API_BASE": loopback_base,
        },
    )
    for setting, value in _LITELLM_CONFIG["litellm_settings"].items():
        if setting != "callbacks":
            monkeypatch.setattr(litellm, setting, value)
    try:
        yield sent
    finally:
        await runner.cleanup()


async def _gateway_upstream(
    monkeypatch: pytest.MonkeyPatch,
    sent: list[dict],
    *,
    provider: str,
    model_name: str,
    body: dict,
    credentials: dict[str, str] | None = None,
) -> dict:
    """Run a Messages body through the gateway hook and LiteLLM's router."""

    async def provider_credentials(**_: object) -> dict[str, str]:
        return {**_CREDENTIALS[provider], **(credentials or {})}

    async def platform_facts(
        *, organization_id: object, selections: list[Any]
    ) -> list[CatalogModelFacts]:
        from tracecat.agent.catalog.cloud_matching import is_cloud_catalog_provider
        from tracecat.agent.catalog.server_facts import (
            compute_stored_auto_match,
            resolve_catalog_row_facts,
        )

        del organization_id
        merged_creds = {**_CREDENTIALS[provider], **(credentials or {})}
        cred_meta = {
            k: v
            for k, v in {
                "foundation_model_id": merged_creds.get("AWS_FOUNDATION_MODEL_ID"),
                "inference_profile_id": merged_creds.get("AWS_INFERENCE_PROFILE_ID"),
                "model_id": merged_creds.get("AWS_MODEL_ID")
                or merged_creds.get("AZURE_MODEL_ID"),
                "vertex_ai_model": merged_creds.get("VERTEX_AI_MODEL"),
                "azure_ai_model_name": merged_creds.get("AZURE_AI_MODEL_NAME"),
            }.items()
            if v
        }
        results: list[CatalogModelFacts] = []
        for selection in selections:
            row = next(
                (
                    entry
                    for entry in _platform_models(selection.model_provider)
                    if entry["model_name"] == selection.model_name
                ),
                None,
            )
            if row is not None:
                results.append(CatalogModelFacts.from_metadata(row["metadata"]))
            elif is_cloud_catalog_provider(selection.model_provider):
                assignment = compute_stored_auto_match(
                    selection.model_provider, selection.model_name, cred_meta
                )
                results.append(
                    resolve_catalog_row_facts(
                        cred_meta,
                        organization_id="00000000-0000-0000-0000-000000000002",
                        model_provider=selection.model_provider,
                        model_name=selection.model_name,
                        matched_model_id=assignment.matched_model_id,
                        match_source=assignment.match_source,
                    )
                )
            else:
                results.append(CatalogModelFacts())
        return results

    monkeypatch.setattr(
        "tracecat.agent.gateway.get_provider_credentials", provider_credentials
    )
    monkeypatch.setattr(
        "tracecat.agent.gateway.load_selected_model_facts", platform_facts
    )
    data = await TracecatCallbackHandler().async_pre_call_hook(
        user_api_key_dict=UserAPIKeyAuth(
            api_key="llm-token",
            metadata={
                "workspace_id": "00000000-0000-0000-0000-000000000001",
                "organization_id": "00000000-0000-0000-0000-000000000002",
                "session_id": "00000000-0000-0000-0000-000000000003",
                "model": model_name,
                "provider": provider,
                "model_settings": {},
                "use_workspace_credentials": True,
            },
        ),
        cache=cast(DualCache, object()),
        data=dict(body),
        call_type="anthropic_messages",
    )
    data.pop("client", None)
    if (
        provider == "vertex_ai"
        and routes_to_claude(data["model"])
        and (loopback := _CREDENTIALS["vertex_ai"].get("_LOOPBACK_API_BASE"))
    ):
        data["api_base"] = loopback
    router = Router(
        model_list=_LITELLM_CONFIG["model_list"], num_retries=0, retry_after=0
    )
    sent.clear()
    with pytest.raises(Exception):  # noqa: B017 - every upstream answers 400
        await router.aanthropic_messages(**data)
    [upstream] = sent
    return upstream


def _reasoning_fields(upstream: dict) -> dict[str, Any]:
    """The reasoning-related fields of an upstream request body."""
    body = upstream["body"]
    fields = {
        key: body[key]
        for key in ("reasoning", "reasoning_effort", "thinking", "output_config")
        if key in body
    }
    if body.get("think") is not None:
        fields["think"] = body["think"]
    if thinking_config := body.get("generationConfig", {}).get("thinkingConfig"):
        fields["thinkingConfig"] = thinking_config
    if extra := body.get("additionalModelRequestFields"):
        fields["additionalModelRequestFields"] = extra
    return fields


_MANAGED_CASES = [
    # (provider, model, extra credentials, level, upstream reasoning fields)
    pytest.param(
        "openai", "gpt-5.4", None, ReasoningLevel.LOW,
        {"reasoning": {"effort": "low", "summary": "detailed"}},
        id="openai-low",
    ),
    pytest.param(
        "openai", "gpt-5", None, ReasoningLevel.MINIMAL,
        {"reasoning": {"effort": "minimal", "summary": "detailed"}},
        id="openai-minimal",
    ),
    pytest.param(
        "openai", "gpt-5.4", None, ReasoningLevel.OFF,
        {"reasoning": {"effort": "none", "summary": "detailed"}},
        id="openai-off",
    ),
    pytest.param(
        "gemini", "gemini-2.5-flash", None, ReasoningLevel.MEDIUM,
        {"thinkingConfig": {"thinkingBudget": 2048, "includeThoughts": True}},
        id="gemini-budget-medium",
    ),
    pytest.param(
        "gemini", "gemini-2.5-flash", None, ReasoningLevel.OFF,
        {"thinkingConfig": {"thinkingBudget": 0, "includeThoughts": False}},
        id="gemini-off",
    ),
    pytest.param(
        "gemini", "gemini-3-flash-preview", None, ReasoningLevel.LOW,
        {"thinkingConfig": {"thinkingLevel": "low", "includeThoughts": True}},
        id="gemini-level-low",
    ),
    pytest.param(
        "vertex_ai", "gemini-2.5-flash", {"VERTEX_AI_MODEL": "gemini-2.5-flash"},
        ReasoningLevel.LOW,
        {"thinkingConfig": {"thinkingBudget": 1024, "includeThoughts": True}},
        id="vertex-gemini-low",
    ),
    pytest.param(
        "vertex_ai", "gemini-2.5-flash", {"VERTEX_AI_MODEL": "gemini-2.5-flash"},
        ReasoningLevel.OFF,
        {"thinkingConfig": {"thinkingBudget": 0, "includeThoughts": False}},
        id="vertex-gemini-off",
    ),
    pytest.param(
        "mistral", "mistral-small-latest", None, ReasoningLevel.HIGH,
        {"reasoning_effort": "high"},
        id="mistral-high",
    ),
    pytest.param(
        "mistral", "mistral-small-latest", None, ReasoningLevel.OFF,
        {"reasoning_effort": "none"},
        id="mistral-off",
    ),
    pytest.param(
        "mistral", "codestral-latest", None, ReasoningLevel.OFF, {},
        id="mistral-non-reasoning-off",
    ),
    pytest.param(
        "mistral", "codestral-latest", None, ReasoningLevel.HIGH, {},
        id="mistral-non-reasoning-high",
    ),
    pytest.param(
        "mistral", "magistral-medium-latest", None, ReasoningLevel.OFF, {},
        id="mistral-magistral-off",
    ),
    pytest.param(
        "azure_openai", "gpt-5", {"AZURE_DEPLOYMENT_NAME": "gpt-5"},
        ReasoningLevel.LOW, {"reasoning_effort": "low"},
        id="azure-openai-low",
    ),
    pytest.param(
        "azure_openai", "gpt-5.2", {"AZURE_DEPLOYMENT_NAME": "gpt-5.2"},
        ReasoningLevel.OFF, {"reasoning_effort": "none"},
        id="azure-openai-off",
    ),
    pytest.param(
        "azure_openai", "gpt-5", {"AZURE_DEPLOYMENT_NAME": "gpt-5"},
        ReasoningLevel.OFF, {},
        id="azure-openai-off-rejected",
    ),
    pytest.param(
        # LiteLLM looks the model up by deployment name, so an unknown one drops none.
        "azure_openai", "gpt-5.2", {"AZURE_DEPLOYMENT_NAME": "synthetic-deployment"},
        ReasoningLevel.OFF, {},
        id="azure-openai-unknown-deployment-off",
    ),
    pytest.param(
        "bedrock", "openai.gpt-oss-120b-1:0",
        {"AWS_MODEL_ID": "openai.gpt-oss-120b-1:0"}, ReasoningLevel.LOW,
        {"additionalModelRequestFields": {"reasoning_effort": "low"}},
        id="bedrock-gpt-oss-low",
    ),
    pytest.param(
        "bedrock", "amazon.nova-2-lite-v1:0",
        {"AWS_MODEL_ID": "amazon.nova-2-lite-v1:0"}, ReasoningLevel.LOW,
        {
            "additionalModelRequestFields": {
                "reasoningConfig": {"type": "enabled", "maxReasoningEffort": "low"}
            }
        },
        id="bedrock-nova-low",
    ),
    pytest.param(
        "bedrock", "amazon.nova-2-lite-v1:0",
        {"AWS_MODEL_ID": "amazon.nova-2-lite-v1:0"}, ReasoningLevel.OFF, {},
        id="bedrock-nova-off",
    ),
    pytest.param(
        "bedrock", "amazon.nova-2-lite-v1:0",
        {"AWS_MODEL_ID": "amazon.nova-2-lite-v1:0"}, ReasoningLevel.MINIMAL,
        {
            "additionalModelRequestFields": {
                "reasoningConfig": {"type": "enabled", "maxReasoningEffort": "low"}
            }
        },
        id="bedrock-nova-minimal",
    ),
    pytest.param(
        "bedrock", "openai.gpt-oss-120b-1:0",
        {"AWS_MODEL_ID": "openai.gpt-oss-120b-1:0"}, ReasoningLevel.OFF, {},
        id="bedrock-gpt-oss-off",
    ),
    pytest.param(
        "bedrock", "us.deepseek.r1-v1:0", {"AWS_MODEL_ID": "us.deepseek.r1-v1:0"},
        ReasoningLevel.HIGH, {},
        id="bedrock-deepseek-high",
    ),
    pytest.param(
        "bedrock",
        "prod-nova-profile",
        {
            "AWS_INFERENCE_PROFILE_ID": (
                "arn:aws:bedrock:us-east-1:000000000000:"
                "application-inference-profile/synthetic-nova"
            ),
            "AWS_FOUNDATION_MODEL_ID": "amazon.nova-2-lite-v1:0",
        },
        ReasoningLevel.LOW,
        {
            "additionalModelRequestFields": {
                "reasoningConfig": {"type": "enabled", "maxReasoningEffort": "low"}
            }
        },
        id="bedrock-app-profile-arn-nova-low",
    ),
    pytest.param(
        "azure_openai",
        "custom-prod-gpt54",
        {
            "AZURE_DEPLOYMENT_NAME": "my-custom-prod-deployment",
            "AZURE_MODEL_ID": "gpt-5.4",
        },
        ReasoningLevel.OFF,
        {"reasoning_effort": "none"},
        id="azure-openai-resolved-custom-deployment-off",
    ),
    pytest.param(
        "openrouter", "google/gemini-2.5-pro", None, ReasoningLevel.LOW,
        {"reasoning": {"effort": "low"}},
        id="openrouter-low",
    ),
    pytest.param(
        "openrouter", "synthetic/unmapped-model", None, ReasoningLevel.MAX,
        {"reasoning": {"effort": "max"}},
        id="openrouter-unmapped-max",
    ),
    pytest.param(
        "openrouter", "google/gemini-2.5-pro", None, ReasoningLevel.OFF,
        {"reasoning": {"effort": "none"}},
        id="openrouter-off",
    ),
    pytest.param(
        "ollama", "gpt-oss:20b", None, ReasoningLevel.LOW, {"think": "low"},
        id="ollama-low",
    ),
    pytest.param(
        "ollama", "gpt-oss:20b", None, ReasoningLevel.XHIGH, {"think": "high"},
        id="ollama-gpt-oss-xhigh",
    ),
    pytest.param(
        "ollama", "gpt-oss:20b", None, ReasoningLevel.OFF, {"think": False},
        id="ollama-gpt-oss-off",
    ),
    pytest.param(
        "ollama", "qwen3:8b", None, ReasoningLevel.MINIMAL, {"think": True},
        id="ollama-minimal",
    ),
    pytest.param(
        "ollama", "qwen3:8b", None, ReasoningLevel.OFF, {"think": False},
        id="ollama-off",
    ),
    pytest.param(
        "vllm", "synthetic/reasoner", None, ReasoningLevel.LOW,
        {"reasoning_effort": "low"},
        id="vllm-low",
    ),
    pytest.param(
        "litellm", "gpt-5", None, ReasoningLevel.MINIMAL,
        {"reasoning_effort": "minimal"},
        id="litellm-minimal",
    ),
    pytest.param(
        "custom-model-provider", "synthetic-model", None, ReasoningLevel.LOW,
        {"reasoning_effort": "low"},
        id="custom-low",
    ),
    pytest.param(
        "custom-model-provider", "synthetic-model", None, ReasoningLevel.OFF,
        {"reasoning_effort": "none"},
        id="custom-off",
    ),
    pytest.param(
        "anthropic", "claude-sonnet-4-6", None, ReasoningLevel.LOW,
        {
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": "low"},
        },
        id="anthropic-low",
    ),
    pytest.param(
        "anthropic", "claude-haiku-4-5", None, ReasoningLevel.MEDIUM,
        {"thinking": {"type": "enabled", "budget_tokens": 2048, "display": "summarized"}},
        id="anthropic-budget-medium",
    ),
    pytest.param(
        "bedrock", "us.anthropic.claude-sonnet-4-6", _BEDROCK_CLAUDE,
        ReasoningLevel.LOW,
        {
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": "low"},
        },
        id="bedrock-claude-low",
    ),
    pytest.param(
        "bedrock", "us.anthropic.claude-sonnet-4-6", _BEDROCK_CLAUDE,
        ReasoningLevel.OFF, {"thinking": {"type": "disabled"}},
        id="bedrock-claude-off",
    ),
    pytest.param(
        "bedrock", "us.anthropic.claude-sonnet-4-6",
        {**_BEDROCK_CLAUDE, "AWS_BEDROCK_USE_CONVERSE": "true"}, ReasoningLevel.LOW,
        {
            "additionalModelRequestFields": {
                "thinking": {"type": "adaptive", "display": "omitted"},
                "output_config": {"effort": "low"},
            }
        },
        id="bedrock-converse-claude-low",
    ),
    pytest.param(
        "vertex_ai", "claude-sonnet-4-6", {"VERTEX_AI_MODEL": "claude-sonnet-4-6"},
        ReasoningLevel.MEDIUM,
        {
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": "medium"},
        },
        id="vertex-claude-medium",
    ),
    pytest.param(
        "azure_ai", "claude-sonnet-4-6", {"AZURE_AI_MODEL_NAME": "claude-sonnet-4-6"},
        ReasoningLevel.LOW,
        {
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": "low"},
        },
        id="azure-ai-claude-low",
    ),
    pytest.param(
        "openrouter", "anthropic/claude-sonnet-4.6", None, ReasoningLevel.LOW,
        {
            "reasoning_effort": "low",
            "thinking": {"type": "adaptive", "display": "omitted"},
        },
        id="openrouter-claude-low",
    ),
    # A runtime without per-model effort knowledge sends every model a budget.
    pytest.param(
        "gemini", "gemini-3-pro-preview", None, ReasoningLevel.LOW,
        {"thinkingConfig": {"thinkingLevel": "low", "includeThoughts": True}},
        id="budget-gemini-3-low",
    ),
    pytest.param(
        "gemini", "gemini-2.5-pro", None, ReasoningLevel.HIGH,
        {"thinkingConfig": {"thinkingBudget": 4096, "includeThoughts": True}},
        id="budget-gemini-2.5-high",
    ),
    pytest.param(
        "mistral", "magistral-medium-latest", None, ReasoningLevel.HIGH,
        {"reasoning_effort": "high"},
        id="budget-mistral-high",
    ),
    pytest.param(
        "anthropic", "claude-haiku-4-5", None, ReasoningLevel.MEDIUM,
        {"thinking": {"type": "enabled", "budget_tokens": 2048, "display": "summarized"}},
        id="budget-anthropic-medium",
    ),
    pytest.param(
        "bedrock", "us.anthropic.claude-sonnet-4-6", _BEDROCK_CLAUDE,
        ReasoningLevel.LOW,
        {"thinking": {"type": "enabled", "budget_tokens": 1024, "display": "summarized"}},
        id="budget-bedrock-claude-low",
    ),
    # A catalog row without levels lets an agent pick minimal; Claude sends low.
    pytest.param(
        "bedrock", "us.anthropic.claude-sonnet-4-6", _BEDROCK_CLAUDE,
        ReasoningLevel.MINIMAL,
        {
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": "low"},
        },
        id="minimal-bedrock-claude-as-low",
    ),
]  # fmt: skip


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("provider", "model_name", "credentials", "level", "expected"), _MANAGED_CASES
)
async def test_gateway_sends_level_as_provider_parameter(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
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
        incoming = _cli_request(provider, model_name, cli_level)
    body = _proxy_forwarded(managed_route, incoming, level)

    upstream = await _gateway_upstream(
        monkeypatch,
        upstream_requests,
        provider=provider,
        model_name=model_name,
        body=body,
        credentials=credentials,
    )

    assert _reasoning_fields(upstream) == expected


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

    body = _proxy_forwarded(
        route, _cli_request(provider, "synthetic-model", level), level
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

    body = _proxy_forwarded(
        route, _cli_request("litellm", "claude-haiku-4-5", level), level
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
    upstream_requests: list[dict],
    upstream_provider: str,
    upstream_model: str,
    expected: dict[str, Any],
) -> None:
    # A LiteLLM proxy behind passthrough runs the same Messages bridge.
    route = LLMRoute(base_url="https://upstream.synthetic", model_provider="litellm")
    body = _proxy_forwarded(
        route,
        _cli_request("litellm", upstream_model, ReasoningLevel.LOW),
        ReasoningLevel.LOW,
    )
    body["model"] = f"{upstream_provider}/{upstream_model}"
    router = Router(model_list=_LITELLM_CONFIG["model_list"], num_retries=0)

    with pytest.raises(Exception):  # noqa: B017 - every upstream answers 400
        await router.aanthropic_messages(**body, api_key="synthetic-key")

    [upstream] = upstream_requests
    assert _reasoning_fields(upstream) == expected


def test_routing_plan_keys_each_agent_level_by_its_request_model() -> None:
    plan = build_llm_routing_plan(
        SandboxAgentConfig(
            model_name="gpt-5",
            model_provider="openai",
            reasoning_effort=ReasoningLevel.MINIMAL,
        ),
        [
            SandboxSubagentConfig(
                alias="child",
                description="Synthetic child",
                prompt="Synthetic prompt",
                model_route="openai/gpt-5::tracecat-subagent::child",
                config=SandboxAgentConfig(
                    model_name="gpt-5",
                    model_provider="openai",
                    reasoning_effort=ReasoningLevel.HIGH,
                ),
                mcp_auth_token="synthetic-token",
            )
        ],
    )

    assert plan.reasoning_for("openai/gpt-5") == ReasoningLevel.MINIMAL
    assert (
        plan.reasoning_for("openai/gpt-5::tracecat-subagent::child")
        == ReasoningLevel.HIGH
    )
    assert plan.reasoning_for("unknown") is None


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
    pytest.param(
        "openai",
        "gpt-5.4",
        None,
        {"reasoning": {"effort": "medium", "summary": "detailed"}},
        id="openai",
    ),
    pytest.param(
        "gemini",
        "gemini-3-flash-preview",
        None,
        {"thinkingConfig": {"thinkingLevel": "medium", "includeThoughts": True}},
        id="gemini",
    ),
    pytest.param(
        "mistral",
        "mistral-small-latest",
        None,
        # Mistral reasoning is binary (none / high), so LiteLLM maps medium to high.
        {"reasoning_effort": "high"},
        id="mistral",
    ),
    pytest.param(
        "mistral",
        "codestral-latest",
        None,
        {},
        id="mistral-off-only-no-thinking",
    ),
    pytest.param(
        "bedrock",
        "openai.gpt-oss-120b-1:0",
        {"AWS_MODEL_ID": "openai.gpt-oss-120b-1:0"},
        {"additionalModelRequestFields": {"reasoning_effort": "medium"}},
        id="bedrock-gpt-oss",
    ),
    pytest.param(
        "anthropic",
        "claude-sonnet-4-6",
        None,
        {
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": "medium"},
        },
        id="anthropic",
    ),
]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("provider", "model_name", "credentials", "expected"), _DEFAULT_MEDIUM_CASES
)
async def test_unset_agent_defaults_to_medium_and_keeps_off_only_off(
    monkeypatch: pytest.MonkeyPatch,
    upstream_requests: list[dict],
    provider: str,
    model_name: str,
    credentials: dict[str, str] | None,
    expected: dict[str, Any],
) -> None:
    config = SandboxAgentConfig(model_name=model_name, model_provider=provider)
    plan = build_llm_routing_plan(config)
    cli_body = _cli_request(provider, model_name, config.reasoning_effort)
    request = plan.managed_route.prepare_forward_request(
        path="/v1/messages",
        headers={"Content-Type": "application/json"},
        body=orjson.dumps(cli_body),
        data=cli_body,
        reasoning=plan.reasoning_for(cli_body["model"]),
    )

    upstream = await _gateway_upstream(
        monkeypatch,
        upstream_requests,
        provider=provider,
        model_name=model_name,
        body=orjson.loads(request.body),
        credentials=credentials,
    )

    assert _reasoning_fields(upstream) == expected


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
        model_name=model_name,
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

    if level is None:
        start = args.index("--max-thinking-tokens")
        assert args[start : start + 4] == [
            "--max-thinking-tokens",
            "1024",
            "--effort",
            "medium",
        ]
        return

    expected: dict[ReasoningLevel, list[str]] = {
        ReasoningLevel.OFF: ["--thinking", "disabled"],
        # The proxy restates each level's budget; ``--effort`` carries the level.
        ReasoningLevel.LOW: ["--max-thinking-tokens", "1024", "--effort", "low"],
        ReasoningLevel.MEDIUM: ["--max-thinking-tokens", "1024", "--effort", "medium"],
        ReasoningLevel.HIGH: ["--max-thinking-tokens", "1024", "--effort", "high"],
        ReasoningLevel.XHIGH: ["--max-thinking-tokens", "1024", "--effort", "xhigh"],
        ReasoningLevel.MAX: ["--max-thinking-tokens", "1024", "--effort", "max"],
    }
    flags = expected[level]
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
