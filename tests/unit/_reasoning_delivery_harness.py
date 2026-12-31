"""Shared harness for capturing LiteLLM upstream reasoning requests in unit tests.

Both ``test_claude_code_reasoning.py`` and
``test_agent_catalog_reasoning_delivery.py`` send Messages bodies through the
host LLM proxy, Tracecat's gateway pre-call hook, and the pinned LiteLLM Router
configured from ``litellm_config.yaml``, intercepting the outbound HTTP request
without calling any external provider.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from functools import cache
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import httpx
import litellm
import orjson
import pytest
import yaml
from aiohttp import web
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from litellm.caching.dual_cache import DualCache
from litellm.llms.vertex_ai.vertex_llm_base import VertexBase
from litellm.proxy._types import UserAPIKeyAuth
from litellm.router import Router
from litellm.rust_bridge.host import http_transport as litellm_rust_http_transport

from tracecat.agent.catalog.bundled import (
    iter_platform_catalog_entries,
    read_platform_catalog_document,
)
from tracecat.agent.catalog.cloud_matching import is_cloud_catalog_provider
from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.reasoning import (
    ClaudeThinkingMode,
    claude_thinking_mode,
    reads_anthropic_thinking,
    routes_to_claude,
)
from tracecat.agent.catalog.server_facts import (
    compute_stored_auto_match,
    resolve_catalog_row_facts,
)
from tracecat.agent.catalog.types import CatalogModelFacts, ModelKey
from tracecat.agent.gateway import TracecatCallbackHandler, _model_facts_cache
from tracecat.agent.gateway_credentials import _CLOUD_METADATA_TO_CREDENTIAL_KEY
from tracecat.agent.llm_routing import get_litellm_route_model
from tracecat.agent.provider.types import (
    ProviderCredentialSource,
    ResolvedProviderCredentials,
)
from tracecat.agent.runtime.claude_code.reasoning import claude_code_reasoning_options
from tracecat.agent.sandbox.llm_proxy import LLMRoute

LITELLM_CONFIG: dict[str, Any] = yaml.safe_load(
    (
        Path(__file__).resolve().parents[2] / "tracecat/agent/litellm_config.yaml"
    ).read_text()
)

CREDENTIALS: dict[str, dict[str, str]] = {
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

BEDROCK_CLAUDE = {"AWS_MODEL_ID": "us.anthropic.claude-sonnet-4-6"}


def _resolved_credentials(values: dict[str, str]) -> ResolvedProviderCredentials:
    return ResolvedProviderCredentials(
        source=ProviderCredentialSource.WORKSPACE_SECRET, provider="", values=values
    )


@cache
def _bundled_platform_model_facts() -> Mapping[ModelKey, CatalogModelFacts]:
    """Bundled active platform model facts keyed by identity for test DB stubbing."""
    return {
        ModelKey(
            entry.model_provider, entry.model_name
        ): CatalogModelFacts.from_metadata(entry.metadata)
        for entry in iter_platform_catalog_entries(read_platform_catalog_document())
    }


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


def cli_request(
    provider: str, model_name: str, level: ReasoningLevel
) -> dict[str, Any]:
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
        case {"type": "enabled"} if (
            claude_thinking_mode(model_name, provider) is ClaudeThinkingMode.BUDGET
        ):
            body["thinking"] = {**options.thinking, "display": "omitted"}
            del body["output_config"]
        case _:
            body["thinking"] = {"type": "adaptive", "display": "omitted"}
    return body


def proxy_forwarded(
    route: LLMRoute, body: dict[str, Any], level: ReasoningLevel | None
) -> dict[str, Any]:
    """The body the host LLM proxy forwards for an agent at ``level``."""
    request = route.prepare_forward_request(
        path="/v1/messages",
        headers={"Content-Type": "application/json"},
        body=orjson.dumps(body),
        data=body,
        reasoning=level,
    )
    return orjson.loads(request.body)


def build_litellm_router() -> Router:
    return Router(
        model_list=LITELLM_CONFIG["model_list"],
        **LITELLM_CONFIG["router_settings"],
        num_retries=0,
        retry_after=0,
    )


@asynccontextmanager
async def capture_upstream_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[list[dict[str, Any]]]:
    """Record each request LiteLLM sends upstream and answer it with a 400."""
    sent: list[dict[str, Any]] = []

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
    monkeypatch.setattr(
        litellm_rust_http_transport,
        "sends_through_python",
        lambda _client, _timeout=None: True,
    )
    monkeypatch.setattr(VertexBase, "_ensure_access_token", vertex_token)
    monkeypatch.setattr(VertexBase, "_ensure_access_token_async", vertex_token_async)
    monkeypatch.setitem(
        CREDENTIALS,
        "vertex_ai",
        {
            **CREDENTIALS["vertex_ai"],
            "GOOGLE_API_CREDENTIALS": _synthetic_vertex_credentials(
                f"{loopback_base}/token"
            ),
            "_LOOPBACK_API_BASE": loopback_base,
        },
    )
    for setting, value in LITELLM_CONFIG["litellm_settings"].items():
        if setting != "callbacks":
            monkeypatch.setattr(litellm, setting, value)
    try:
        yield sent
    finally:
        await runner.cleanup()


async def gateway_upstream(
    monkeypatch: pytest.MonkeyPatch,
    sent: list[dict[str, Any]],
    *,
    router: Router,
    provider: str,
    model_name: str,
    body: dict[str, Any],
    credentials: dict[str, str] | None = None,
    routes: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run a Messages body through the gateway hook and LiteLLM's router."""

    async def provider_credentials(
        *, provider: str = provider, **_: object
    ) -> ResolvedProviderCredentials:
        return _resolved_credentials({**CREDENTIALS[provider], **(credentials or {})})

    async def platform_facts(
        *, organization_id: object, selections: list[Any]
    ) -> list[CatalogModelFacts]:
        del organization_id
        facts_by_key = _bundled_platform_model_facts()
        merged_creds = {**CREDENTIALS[provider], **(credentials or {})}
        cred_meta = {
            meta_key: value
            for meta_key, cred_key in _CLOUD_METADATA_TO_CREDENTIAL_KEY.items()
            if (value := merged_creds.get(cred_key))
        }
        results: list[CatalogModelFacts] = []
        for selection in selections:
            key = ModelKey(selection.model_provider, selection.model_name)
            if (facts := facts_by_key.get(key)) is not None:
                results.append(facts)
            elif is_cloud_catalog_provider(selection.model_provider):
                assignment = compute_stored_auto_match(
                    selection.model_provider, selection.model_name, cred_meta
                )
                results.append(
                    resolve_catalog_row_facts(
                        cred_meta,
                        organization_id=UUID("00000000-0000-0000-0000-000000000002"),
                        model_provider=selection.model_provider,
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
    await _model_facts_cache.clear()
    metadata: dict[str, Any] = {
        "workspace_id": "00000000-0000-0000-0000-000000000001",
        "organization_id": "00000000-0000-0000-0000-000000000002",
        "session_id": "00000000-0000-0000-0000-000000000003",
        "usage": {},
        "model": model_name,
        "provider": provider,
        "model_settings": {},
        "use_workspace_credentials": True,
    }
    if routes is not None:
        metadata["routes"] = routes
    data = await TracecatCallbackHandler().async_pre_call_hook(
        user_api_key_dict=UserAPIKeyAuth(
            api_key="llm-token",
            metadata=metadata,
        ),
        cache=cast(DualCache, object()),
        data=dict(body),
        call_type="anthropic_messages",
    )
    data.pop("client", None)
    if (
        provider == "vertex_ai"
        and routes_to_claude(data["model"])
        and (loopback := CREDENTIALS["vertex_ai"].get("_LOOPBACK_API_BASE"))
    ):
        data["api_base"] = loopback
    sent.clear()
    with pytest.raises(Exception):  # noqa: B017 - every upstream answers 400
        await router.aanthropic_messages(**data)
    [upstream] = sent
    return upstream


def reasoning_fields(upstream: dict[str, Any]) -> dict[str, Any]:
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
