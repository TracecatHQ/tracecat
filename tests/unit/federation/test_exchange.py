"""Unit tests for provider federation token exchanges."""

from __future__ import annotations

import asyncio
import time
import urllib.parse
from typing import Any
from unittest.mock import AsyncMock

import httpx
import jwt
import orjson
import pytest
from azure.core.credentials import AccessToken
from azure.core.exceptions import ClientAuthenticationError, ServiceRequestError

from tests.unit.federation.conftest import (
    ANTHROPIC_FEDERATED,
    AZURE_FEDERATED,
    OPENAI_FEDERATED,
    OPENAI_SETTINGS,
    OPENROUTER_FEDERATED,
    ORG_ID,
    decode_assertion,
)
from tracecat.agent.exceptions import (
    ProviderFederationSettingsError,
    ProviderTokenExchangeError,
)
from tracecat.agent.federation import credentials as credentials_module
from tracecat.agent.federation import exchange as exchange_module
from tracecat.agent.federation.schemas import FederatedCredentialsResponse
from tracecat.agent.federation.types import (
    AnthropicFederation,
    ExchangedToken,
    OpenRouterFederation,
)
from tracecat.network import DisallowedUrlError

pytestmark = pytest.mark.usefixtures("db")


class _TokenEndpoint:
    def __init__(self, response: httpx.Response) -> None:
        self.response = response
        self.requests: list[httpx.Request] = []

    def client(self, **_: Any) -> httpx.AsyncClient:
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return self.response

        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    @property
    def payload(self) -> dict[str, Any]:
        [request] = self.requests
        return orjson.loads(request.content)


@pytest.fixture
def token_endpoint(monkeypatch: pytest.MonkeyPatch) -> _TokenEndpoint:
    endpoint = _TokenEndpoint(
        httpx.Response(200, json={"access_token": "exchanged", "expires_in": 600})
    )
    monkeypatch.setattr(exchange_module, "create_outbound_http_client", endpoint.client)
    return endpoint


def _patch_azure_sdk(
    monkeypatch: pytest.MonkeyPatch,
    *,
    get_token: AsyncMock,
) -> list[dict[str, Any]]:
    """Patch azure.identity.aio.ClientAssertionCredential at the SDK boundary."""
    captured: list[dict[str, Any]] = []

    def _factory(**kwargs: Any) -> AsyncMock:
        captured.append(kwargs)
        cred = AsyncMock()
        cred.__aenter__.return_value = cred
        cred.__aexit__.return_value = None
        cred.get_token = get_token
        return cred

    monkeypatch.setattr("azure.identity.aio.ClientAssertionCredential", _factory)
    return captured


@pytest.mark.anyio
async def test_openai_exchange_posts_rfc8693_request(
    token_endpoint: _TokenEndpoint,
) -> None:
    resolved = await exchange_module.exchange_openai(OPENAI_SETTINGS, "jwt")

    assert resolved == ExchangedToken(token="exchanged", expires_in=600)
    [request] = token_endpoint.requests
    assert str(request.url) == exchange_module.OPENAI_TOKEN_URL
    assert token_endpoint.payload == {
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
        "subject_token": "jwt",
        "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
        "identity_provider_id": "idp_1",
        "service_account_id": "sa_1",
    }


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("anthropic_workspace_id", "expect_workspace"),
    [("wrkspc_1", True), (None, False)],
)
async def test_anthropic_exchange_posts_jwt_bearer_request(
    token_endpoint: _TokenEndpoint,
    anthropic_workspace_id: str | None,
    expect_workspace: bool,
) -> None:
    settings = AnthropicFederation(
        organization_id="ant-org",
        federation_rule_id="fdrl_1",
        service_account_id="svac_1",
        workspace_id=anthropic_workspace_id,
    )
    resolved = await exchange_module.exchange_anthropic(settings, "jwt")

    assert resolved == ExchangedToken(token="exchanged", expires_in=600)
    [request] = token_endpoint.requests
    assert str(request.url) == exchange_module.ANTHROPIC_TOKEN_URL
    payload = token_endpoint.payload
    assert payload["grant_type"] == "urn:ietf:params:oauth:grant-type:jwt-bearer"
    assert payload["assertion"] == "jwt"
    assert payload["federation_rule_id"] == "fdrl_1"
    assert payload["organization_id"] == "ant-org"
    assert payload["service_account_id"] == "svac_1"
    assert ("workspace_id" in payload) is expect_workspace


@pytest.mark.anyio
async def test_openrouter_exchange_posts_form_encoded_rfc8693_request(
    token_endpoint: _TokenEndpoint,
) -> None:
    settings = OpenRouterFederation(federation_policy_id="policy-1")
    resolved = await exchange_module.exchange_openrouter(settings, "jwt")

    assert resolved == ExchangedToken(token="exchanged", expires_in=600)
    [request] = token_endpoint.requests
    assert str(request.url) == "https://openrouter.ai/api/v1/oauth/token"
    assert request.headers["content-type"] == "application/x-www-form-urlencoded"
    assert dict(urllib.parse.parse_qsl(request.content.decode())) == {
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
        "subject_token": "jwt",
        "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
        "federation_policy_id": "policy-1",
        "scope": "inference",
    }


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("response", "match", "retryable"),
    [
        (
            httpx.Response(
                401,
                json={"error": "invalid_grant", "error_description": "rule mismatch"},
            ),
            "401: invalid_grant: rule mismatch",
            False,
        ),
        (httpx.Response(403, text="secret html"), "403: no error details", False),
        (httpx.Response(429, json={"error": "slow_down"}), "429: slow_down", True),
        (httpx.Response(503, text="unavailable"), "503: no error details", True),
        (httpx.Response(200, json={"token_type": "Bearer"}), "no access_token", False),
        (httpx.Response(200, json={"access_token": ""}), "no access_token", False),
    ],
)
async def test_exchange_failures_raise_typed_error(
    token_endpoint: _TokenEndpoint,
    response: httpx.Response,
    match: str,
    retryable: bool,
) -> None:
    token_endpoint.response = response

    with pytest.raises(ProviderTokenExchangeError, match=match) as exc_info:
        await exchange_module.exchange_openai(OPENAI_SETTINGS, "jwt")

    assert exc_info.value.retryable is retryable
    assert "secret html" not in str(exc_info.value)


@pytest.mark.anyio
async def test_unreachable_and_egress_blocked_endpoints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _refuse(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(
        exchange_module,
        "create_outbound_http_client",
        lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(_refuse)),
    )
    with pytest.raises(ProviderTokenExchangeError, match="ConnectError") as exc_info:
        await exchange_module.exchange_openai(OPENAI_SETTINGS, "jwt")
    assert exc_info.value.retryable is True

    def _blocked(**_: object) -> object:
        raise DisallowedUrlError("blocked")

    monkeypatch.setattr(exchange_module, "create_outbound_http_client", _blocked)
    with pytest.raises(ProviderTokenExchangeError, match="egress") as exc_info:
        await exchange_module.exchange_openai(OPENAI_SETTINGS, "jwt")
    assert exc_info.value.retryable is False


@pytest.mark.anyio
async def test_static_credentials_are_not_exchanged(
    token_endpoint: _TokenEndpoint,
) -> None:
    with pytest.raises(ProviderFederationSettingsError, match="do not use") as exc:
        await credentials_module.require_federated_provider("openai").resolve(
            "openai",
            {"OPENAI_API_KEY": "sk-1"},
            organization_id=ORG_ID,
        )

    assert exc.value.field == "OPENAI_IDENTITY_PROVIDER_ID"
    assert token_endpoint.requests == []


@pytest.mark.anyio
async def test_federated_providers_resolve_via_registry(
    token_endpoint: _TokenEndpoint,
) -> None:
    openai_res = await credentials_module.require_federated_provider("openai").resolve(
        "openai",
        dict(OPENAI_FEDERATED),
        organization_id=ORG_ID,
    )
    assert openai_res == FederatedCredentialsResponse(
        credentials={"OPENAI_API_KEY": "exchanged"}, expires_in=600
    )

    anthropic_res = await credentials_module.require_federated_provider(
        "anthropic"
    ).resolve(
        "anthropic",
        dict(ANTHROPIC_FEDERATED),
        organization_id=ORG_ID,
    )
    assert anthropic_res == FederatedCredentialsResponse(
        credentials={"ANTHROPIC_API_KEY": "exchanged"}, expires_in=600
    )

    openrouter_res = await credentials_module.require_federated_provider(
        "openrouter"
    ).resolve(
        "openrouter",
        {**OPENROUTER_FEDERATED, "OPENROUTER_PASSTHROUGH": "false"},
        organization_id=ORG_ID,
    )
    assert openrouter_res == FederatedCredentialsResponse(
        credentials={"OPENROUTER_API_KEY": "exchanged"}, expires_in=600
    )
    form = dict(urllib.parse.parse_qsl(token_endpoint.requests[-1].content.decode()))
    claims = await decode_assertion(form["subject_token"], "https://openrouter.ai")
    assert claims["sub"] == f"organization:{ORG_ID}"


@pytest.mark.anyio
async def test_resolve_caches_org_token_coalesces_concurrent_misses_and_skips_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    started = asyncio.Event()
    release = asyncio.Event()
    fail_next = True

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls, fail_next
        calls += 1
        if fail_next:
            fail_next = False
            return httpx.Response(503, text="unavailable")
        if calls == 2:
            started.set()
            await release.wait()
        return httpx.Response(
            200, json={"access_token": f"tok-{calls}", "expires_in": 3600}
        )

    monkeypatch.setattr(
        exchange_module,
        "create_outbound_http_client",
        lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(_handler)),
    )
    spec = credentials_module.require_federated_provider("openai")

    # Failed exchanges are never cached.
    with pytest.raises(ProviderTokenExchangeError):
        await spec.resolve(
            "openai",
            dict(OPENAI_FEDERATED),
            organization_id=ORG_ID,
        )

    # Concurrent misses coalesce into one provider exchange.
    t1 = asyncio.create_task(
        spec.resolve(
            "openai",
            dict(OPENAI_FEDERATED),
            organization_id=ORG_ID,
        )
    )
    await started.wait()
    t2 = asyncio.create_task(
        spec.resolve(
            "openai",
            dict(OPENAI_FEDERATED),
            organization_id=ORG_ID,
        )
    )
    await asyncio.sleep(0)
    release.set()
    r1, r2 = await asyncio.gather(t1, t2)
    assert r1.credentials == {"OPENAI_API_KEY": "tok-2"}
    assert r2 == r1
    assert calls == 2

    # Warm hit reuses the cached org token without another exchange.
    cached = await spec.resolve(
        "openai",
        dict(OPENAI_FEDERATED),
        organization_id=ORG_ID,
    )
    assert cached.credentials == {"OPENAI_API_KEY": "tok-2"}
    assert cached.expires_in is not None and 0 < cached.expires_in <= 3600
    assert calls == 2

    # Changing parsed settings misses the cache and fetches a fresh token.
    changed = await spec.resolve(
        "openai",
        {**OPENAI_FEDERATED, "OPENAI_SERVICE_ACCOUNT_ID": "sa_2"},
        organization_id=ORG_ID,
    )
    assert changed.credentials == {"OPENAI_API_KEY": "tok-3"}
    assert calls == 3


@pytest.mark.anyio
async def test_azure_exchange_signs_rs256_and_passes_scope_to_sdk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expires_on = int(time.time()) + 3600
    get_token = AsyncMock(return_value=AccessToken("entra-token", expires_on))
    captured = _patch_azure_sdk(monkeypatch, get_token=get_token)

    resolved = await credentials_module.require_federated_provider(
        "azure_openai"
    ).resolve("azure_openai", dict(AZURE_FEDERATED), organization_id=ORG_ID)

    assert resolved.credentials == {"AZURE_AD_TOKEN": "entra-token"}
    assert resolved.expires_in is not None and 3590 <= resolved.expires_in <= 3600
    get_token.assert_awaited_once_with(exchange_module._AZURE_COGNITIVE_SCOPE)
    [kwargs] = captured
    assert (kwargs["tenant_id"], kwargs["client_id"]) == ("tenant", "client")
    assertion = kwargs["func"]()
    assert jwt.get_unverified_header(assertion)["alg"] == "RS256"
    claims = await decode_assertion(assertion, exchange_module.AZURE_AUDIENCE)
    assert claims["sub"] == f"organization:{ORG_ID}"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("error", "retryable"),
    [
        (ClientAuthenticationError("AADSTS700213: no matching credential"), False),
        (ServiceRequestError("connection refused"), True),
    ],
)
async def test_azure_sdk_errors_map_by_retryability(
    monkeypatch: pytest.MonkeyPatch, error: Exception, retryable: bool
) -> None:
    _patch_azure_sdk(monkeypatch, get_token=AsyncMock(side_effect=error))

    with pytest.raises(ProviderTokenExchangeError, match="Azure") as exc_info:
        await credentials_module.require_federated_provider("azure_ai").resolve(
            "azure_ai", dict(AZURE_FEDERATED), organization_id=ORG_ID
        )
    assert exc_info.value.retryable is retryable


@pytest.mark.anyio
async def test_azure_exchange_timeout_and_unexpected_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _hang(*_: str) -> AccessToken:
        await asyncio.sleep(5)
        return AccessToken("never", 0)

    _patch_azure_sdk(monkeypatch, get_token=AsyncMock(side_effect=_hang))
    monkeypatch.setattr(exchange_module, "_EXCHANGE_TIMEOUT_SECONDS", 0.01)
    with pytest.raises(ProviderTokenExchangeError, match="timed out") as exc_info:
        await credentials_module.require_federated_provider("azure_openai").resolve(
            "azure_openai",
            dict(AZURE_FEDERATED),
            organization_id=ORG_ID,
        )
    assert exc_info.value.retryable is True

    _patch_azure_sdk(monkeypatch, get_token=AsyncMock(side_effect=RuntimeError("bug")))
    with pytest.raises(RuntimeError, match="bug"):
        await credentials_module.require_federated_provider("azure_ai").resolve(
            "azure_ai", dict(AZURE_FEDERATED), organization_id=ORG_ID
        )


@pytest.mark.anyio
async def test_exchange_preserves_zero_expires_in_and_omits_secrets_from_repr(
    token_endpoint: _TokenEndpoint,
) -> None:
    token_endpoint.response = httpx.Response(
        200, json={"access_token": "secret-tok-value", "expires_in": 0}
    )

    exchanged = await exchange_module.exchange_openai(OPENAI_SETTINGS, "jwt")
    resolved = await credentials_module.require_federated_provider("openai").resolve(
        "openai",
        dict(OPENAI_FEDERATED),
        organization_id=ORG_ID,
    )

    assert exchanged.expires_in == 0
    assert resolved.expires_in == 0
    assert "secret-tok-value" not in repr(exchanged)
    assert "secret-tok-value" not in repr(resolved)
