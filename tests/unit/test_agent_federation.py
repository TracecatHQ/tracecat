"""Unit tests for provider workload identity federation."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx
import jwt
import orjson
import pytest
from azure.core.exceptions import ClientAuthenticationError, ServiceRequestError
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from pydantic import SecretStr

from tracecat.agent.exceptions import (
    FederatedCredentialRouteError,
    ProviderFederationSettingsError,
    ProviderTokenExchangeError,
)
from tracecat.agent.federation import client as client_module
from tracecat.agent.federation import credentials as credentials_module
from tracecat.agent.federation import exchange as exchange_module
from tracecat.agent.federation import internal_router, issuer
from tracecat.agent.federation.router import router
from tracecat.auth.secrets import get_db_encryption_key
from tracecat.auth.signing_keys import load_signing_key
from tracecat.auth.types import Role
from tracecat.exceptions import AgentModelNotEnabledError
from tracecat.mcp.oidc import signing as mcp_signing
from tracecat.mcp.oidc.config import get_issuer_url as get_mcp_issuer_url
from tracecat.search.embeddings.selection import select_configuration
from tracecat.search.embeddings.types import ProviderConnection
from tracecat.secrets.encryption import encrypt_keyvalues
from tracecat.secrets.schemas import SecretKeyValue

ORG_ID = uuid.UUID("00000000-0000-4000-8000-000000000001")
WORKSPACE_ID = uuid.UUID("00000000-0000-4000-8000-000000000002")
_OPENAI_FEDERATED = {
    "OPENAI_IDENTITY_PROVIDER_ID": "idp_1",
    "OPENAI_SERVICE_ACCOUNT_ID": "sa_1",
}
_AZURE_FEDERATED = {
    "AZURE_USE_WORKLOAD_IDENTITY": "true",
    "AZURE_TENANT_ID": "tenant",
    "AZURE_CLIENT_ID": "client",
}
_ANTHROPIC_FEDERATED = {
    "ANTHROPIC_ORGANIZATION_ID": "ant-org",
    "ANTHROPIC_FEDERATION_RULE_ID": "fdrl_1",
    "ANTHROPIC_SERVICE_ACCOUNT_ID": "svac_1",
}


@pytest.fixture(autouse=True)
def _stable_secret(monkeypatch: pytest.MonkeyPatch):  # pyright: ignore[reportUnusedFunction]
    monkeypatch.setattr(
        "tracecat.auth.signing_keys.get_user_auth_secret", lambda: "test-secret"
    )
    load_signing_key.cache_clear()
    yield
    load_signing_key.cache_clear()


def _decode(token: str, audience: str) -> dict[str, Any]:
    return jwt.decode(
        token,
        key=issuer.get_signing_key().private_key.public_key(),
        algorithms=["ES256"],
        audience=audience,
        issuer=issuer.get_issuer_url(),
    )


def _assertion(audience: str = "aud-1") -> str:
    return issuer.mint_assertion(
        organization_id=ORG_ID, workspace_id=WORKSPACE_ID, audience=audience
    )


@pytest.mark.parametrize("workspace_id", [WORKSPACE_ID, None])
def test_assertion_subject_is_the_org(workspace_id: uuid.UUID | None) -> None:
    token = issuer.mint_assertion(
        organization_id=ORG_ID, workspace_id=workspace_id, audience="aud-1"
    )

    claims = _decode(token, "aud-1")
    assert claims["sub"] == f"organization:{ORG_ID}"
    assert claims["organization_id"] == str(ORG_ID)
    assert claims.get("workspace_id") == (workspace_id and str(workspace_id))
    assert claims["exp"] - claims["iat"] == issuer.ASSERTION_LIFETIME_SECONDS
    assert (
        jwt.get_unverified_header(token)["kid"]
        == issuer.get_signing_key().public_jwk["kid"]
    )


def test_assertions_have_unique_jti() -> None:
    first = _decode(_assertion(), "aud-1")
    second = _decode(_assertion(), "aud-1")
    assert first["jti"] != second["jti"]


def test_issuer_key_is_separate_from_mcp_issuer() -> None:
    assert (
        issuer.get_signing_key().public_jwk["kid"]
        != mcp_signing.get_public_jwk()["kid"]
    )
    assert issuer.get_issuer_url() != get_mcp_issuer_url()


def test_discovery_and_jwks_routes() -> None:
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)

    discovery = client.get("/oauth/llm-federation/.well-known/openid-configuration")
    jwks = client.get("/oauth/llm-federation/.well-known/jwks.json")

    assert discovery.status_code == 200
    assert discovery.json()["issuer"] == issuer.get_issuer_url()
    assert discovery.json()["jwks_uri"] == (
        f"{issuer.get_issuer_url()}/.well-known/jwks.json"
    )
    assert jwks.json() == {"keys": [issuer.get_signing_key().public_jwk]}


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


@pytest.mark.anyio
async def test_openai_exchange_posts_rfc8693_request(
    token_endpoint: _TokenEndpoint,
) -> None:
    resolved = await exchange_module.exchange_openai(_OPENAI_FEDERATED, "jwt")

    assert resolved == {"OPENAI_API_KEY": "exchanged"}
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
    credentials = dict(_ANTHROPIC_FEDERATED)
    if anthropic_workspace_id:
        credentials["ANTHROPIC_WORKSPACE_ID"] = anthropic_workspace_id
    resolved = await exchange_module.exchange_anthropic(credentials, "jwt")

    assert resolved["ANTHROPIC_API_KEY"] == "exchanged"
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
@pytest.mark.parametrize(
    ("response", "message", "retryable"),
    [
        (
            httpx.Response(
                401,
                json={"error": "invalid_grant", "error_description": "rule mismatch"},
            ),
            "401: invalid_grant: rule mismatch",
            False,
        ),
        (
            httpx.Response(403, text="<html>denied</html>"),
            "403: no error details",
            False,
        ),
        (httpx.Response(429, json={"error": "slow_down"}), "429: slow_down", True),
        (httpx.Response(503, text="unavailable"), "503: no error details", True),
        (httpx.Response(200, json={"expires_in": 600}), "no access_token", False),
        (httpx.Response(200, text="not json"), "no access_token", False),
    ],
)
async def test_exchange_failures_raise_typed_error(
    token_endpoint: _TokenEndpoint,
    response: httpx.Response,
    message: str,
    retryable: bool,
) -> None:
    token_endpoint.response = response

    with pytest.raises(ProviderTokenExchangeError, match=message) as exc_info:
        await exchange_module.exchange_openai(_OPENAI_FEDERATED, "jwt")
    assert exc_info.value.retryable is retryable


@pytest.mark.anyio
async def test_unreachable_token_endpoint_is_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(
        exchange_module,
        "create_outbound_http_client",
        lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(refuse)),
    )

    with pytest.raises(ProviderTokenExchangeError, match="unreachable") as exc_info:
        await exchange_module.exchange_openai(_OPENAI_FEDERATED, "jwt")
    assert exc_info.value.retryable


@pytest.mark.parametrize(
    ("provider", "credentials", "expected"),
    [
        ("openai", {"OPENAI_API_KEY": "sk-1"}, False),
        ("openai", {"OPENAI_SERVICE_ACCOUNT_ID": "sa_1"}, True),
        ("anthropic", {"ANTHROPIC_FEDERATION_RULE_ID": "fdrl_1"}, True),
        (
            "azure_openai",
            {**_AZURE_FEDERATED, "AZURE_USE_WORKLOAD_IDENTITY": "false"},
            False,
        ),
        ("azure_ai", _AZURE_FEDERATED, True),
        ("gemini", {"GEMINI_API_KEY": "k"}, False),
    ],
)
def test_uses_workload_identity(
    provider: str, credentials: dict[str, str], expected: bool
) -> None:
    assert credentials_module.uses_workload_identity(provider, credentials) is expected


@pytest.mark.parametrize(
    ("provider", "credentials", "field", "message"),
    [
        (
            "openai",
            {**_OPENAI_FEDERATED, "OPENAI_API_KEY": "sk-1"},
            "OPENAI_API_KEY",
            "OpenAI workload identity cannot be combined with OPENAI_API_KEY",
        ),
        (
            "openai",
            {"OPENAI_IDENTITY_PROVIDER_ID": "idp_1"},
            "OPENAI_SERVICE_ACCOUNT_ID",
            "requires OPENAI_SERVICE_ACCOUNT_ID",
        ),
        (
            "openai",
            {**_OPENAI_FEDERATED, "OPENAI_BASE_URL": "https://proxy.example.com/v1"},
            "OPENAI_BASE_URL",
            "official base URL",
        ),
        (
            "anthropic",
            {"ANTHROPIC_FEDERATION_RULE_ID": "fdrl_1"},
            "ANTHROPIC_ORGANIZATION_ID",
            "requires ANTHROPIC_ORGANIZATION_ID, ANTHROPIC_SERVICE_ACCOUNT_ID",
        ),
        (
            "azure_openai",
            {**_AZURE_FEDERATED, "AZURE_CLIENT_SECRET": "s"},
            "AZURE_CLIENT_SECRET",
            "cannot be combined with AZURE_CLIENT_SECRET",
        ),
        (
            "openai",
            {"OPENAI_API_KEY": ""},
            "OPENAI_API_KEY",
            "OpenAI requires an API key or workload identity",
        ),
        (
            "anthropic",
            {},
            "ANTHROPIC_API_KEY",
            "Anthropic requires an API key or workload identity",
        ),
    ],
)
def test_invalid_federation_settings_fail_loudly(
    provider: str, credentials: dict[str, str], field: str, message: str
) -> None:
    with pytest.raises(ProviderFederationSettingsError, match=message) as exc_info:
        credentials_module.validate_credential_settings(provider, credentials)

    assert exc_info.value.field == field


@pytest.mark.parametrize(
    "credentials",
    [
        {"OPENAI_API_KEY": "sk-1", "OPENAI_BASE_URL": "https://proxy.example.com"},
        {**_OPENAI_FEDERATED, "OPENAI_BASE_URL": "https://api.openai.com/v1"},
        _OPENAI_FEDERATED,
    ],
)
def test_valid_settings_pass(credentials: dict[str, str]) -> None:
    credentials_module.validate_credential_settings("openai", credentials)


@pytest.mark.parametrize(
    ("provider", "credentials", "field"),
    [
        ("openai", _OPENAI_FEDERATED, "OPENAI_IDENTITY_PROVIDER_ID"),
        ("azure_openai", _AZURE_FEDERATED, "AZURE_USE_WORKLOAD_IDENTITY"),
    ],
)
def test_workspace_credentials_never_federate(
    provider: str, credentials: dict[str, str], field: str
) -> None:
    with pytest.raises(ProviderFederationSettingsError, match="organization") as exc:
        credentials_module.reject_workspace_federation(provider, credentials)

    assert exc.value.field == field
    credentials_module.reject_workspace_federation(provider, {"OPENAI_API_KEY": "k"})


@pytest.mark.anyio
async def test_static_credentials_are_not_exchanged(
    token_endpoint: _TokenEndpoint,
) -> None:
    with pytest.raises(ProviderFederationSettingsError, match="do not use") as exc:
        await exchange_module.resolve_federated_credentials(
            "openai",
            {"OPENAI_API_KEY": "sk-1"},
            organization_id=ORG_ID,
            workspace_id=WORKSPACE_ID,
        )

    assert exc.value.field == "OPENAI_IDENTITY_PROVIDER_ID"
    assert token_endpoint.requests == []


@pytest.mark.anyio
async def test_openai_federation_replaces_api_key(
    token_endpoint: _TokenEndpoint,
) -> None:
    resolved = await exchange_module.resolve_federated_credentials(
        "openai",
        dict(_OPENAI_FEDERATED),
        organization_id=ORG_ID,
        workspace_id=WORKSPACE_ID,
    )

    assert resolved == {"OPENAI_API_KEY": "exchanged"}
    claims = _decode(
        token_endpoint.payload["subject_token"], exchange_module.OPENAI_AUDIENCE
    )
    assert claims["sub"] == f"organization:{ORG_ID}"
    assert claims["workspace_id"] == str(WORKSPACE_ID)


@pytest.mark.anyio
async def test_anthropic_federation_replaces_api_key(
    token_endpoint: _TokenEndpoint,
) -> None:
    resolved = await exchange_module.resolve_federated_credentials(
        "anthropic",
        dict(_ANTHROPIC_FEDERATED),
        organization_id=ORG_ID,
        workspace_id=None,
    )

    assert resolved == {"ANTHROPIC_API_KEY": "exchanged"}
    claims = _decode(
        token_endpoint.payload["assertion"], exchange_module.ANTHROPIC_AUDIENCE
    )
    assert claims["sub"] == f"organization:{ORG_ID}"


class _EntraToken:
    token = "entra-token"


class _FakeEntraCredential:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.closed = False

    async def get_token(self, *_: str) -> _EntraToken:
        if self.error is not None:
            raise self.error
        return _EntraToken()

    async def __aenter__(self) -> _FakeEntraCredential:
        return self

    async def __aexit__(self, *_: object) -> None:
        self.closed = True


@pytest.mark.anyio
async def test_azure_federation_sets_entra_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeEntraCredential()
    built: list[dict[str, Any]] = []

    def fake_credential(**kwargs: Any) -> _FakeEntraCredential:
        built.append(kwargs)
        return fake

    monkeypatch.setattr(exchange_module, "ClientAssertionCredential", fake_credential)

    resolved = await exchange_module.resolve_federated_credentials(
        "azure_ai", dict(_AZURE_FEDERATED), organization_id=ORG_ID, workspace_id=None
    )

    assert resolved == {"AZURE_AD_TOKEN": "entra-token"}
    [kwargs] = built
    assert (kwargs["tenant_id"], kwargs["client_id"]) == ("tenant", "client")
    claims = _decode(kwargs["func"](), exchange_module.AZURE_AUDIENCE)
    assert claims["sub"] == f"organization:{ORG_ID}"
    assert fake.closed


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("error", "retryable"),
    [
        (ClientAuthenticationError("AADSTS700213: no matching credential"), False),
        (ServiceRequestError("connection refused"), True),
    ],
)
async def test_azure_token_failure_is_typed(
    monkeypatch: pytest.MonkeyPatch, error: Exception, retryable: bool
) -> None:
    fake = _FakeEntraCredential(error=error)
    monkeypatch.setattr(exchange_module, "ClientAssertionCredential", lambda **_: fake)

    with pytest.raises(ProviderTokenExchangeError, match="Azure") as exc_info:
        await exchange_module.resolve_federated_credentials(
            "azure_openai",
            dict(_AZURE_FEDERATED),
            organization_id=ORG_ID,
            workspace_id=None,
        )
    assert exc_info.value.retryable is retryable
    assert fake.closed


def test_embeddings_skip_federated_openai() -> None:
    def connection(provider: str, keys: dict[str, str]) -> ProviderConnection:
        return ProviderConnection(
            provider=provider,  # pyright: ignore[reportArgumentType]
            models=frozenset(),
            credential_id=uuid.uuid4(),
            environment="default",
            encrypted_keys=encrypt_keyvalues(
                [SecretKeyValue(key=k, value=SecretStr(v)) for k, v in keys.items()],
                key=get_db_encryption_key(),
            ),
        )

    selected = select_configuration(
        [
            connection("openai", _OPENAI_FEDERATED),
            connection("gemini", {"GEMINI_API_KEY": "g-key"}),
        ],
        preferred="openai",
    )

    assert selected is not None
    assert selected[0].spec.provider == "gemini"


def _gateway_role(service_id: str = "tracecat-llm-gateway") -> Role:
    return Role(
        type="service",
        service_id=service_id,  # pyright: ignore[reportArgumentType]
        workspace_id=WORKSPACE_ID,
        organization_id=ORG_ID,
    )


def _patch_catalog_credentials(
    monkeypatch: pytest.MonkeyPatch, credentials: dict[str, str]
) -> None:
    class _CatalogService:
        async def get_catalog_credentials(self, _: uuid.UUID) -> dict[str, str]:
            return dict(credentials)

    @asynccontextmanager
    async def with_session(**_: object) -> AsyncIterator[_CatalogService]:
        yield _CatalogService()

    monkeypatch.setattr(
        internal_router.AgentManagementService, "with_session", with_session
    )


def _internal_request(
    raw_path: bytes = internal_router.FEDERATED_CREDENTIALS_PATH.encode(),
) -> Request:
    return Request({"type": "http", "method": "POST", "raw_path": raw_path})


@pytest.mark.anyio
async def test_internal_exchange_rejects_encoded_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_catalog_credentials(monkeypatch, _OPENAI_FEDERATED)

    with pytest.raises(HTTPException) as exc_info:
        await internal_router.exchange_federated_credentials(
            _internal_request(b"/api/%69nternal/llm-federation/credentials"),
            _gateway_role(),
            internal_router.FederatedCredentialsRequest(
                provider="openai", catalog_id=uuid.uuid4()
            ),
        )
    assert exc_info.value.status_code == 404


@pytest.mark.anyio
async def test_internal_exchange_returns_only_token_fields(
    monkeypatch: pytest.MonkeyPatch, token_endpoint: _TokenEndpoint
) -> None:
    _patch_catalog_credentials(monkeypatch, _OPENAI_FEDERATED)

    response = await internal_router.exchange_federated_credentials(
        _internal_request(),
        _gateway_role(),
        internal_router.FederatedCredentialsRequest(
            provider="openai", catalog_id=uuid.uuid4()
        ),
    )

    assert response.credentials == {"OPENAI_API_KEY": "exchanged"}
    claims = _decode(
        token_endpoint.payload["subject_token"], exchange_module.OPENAI_AUDIENCE
    )
    assert claims["workspace_id"] == str(WORKSPACE_ID)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("role", "credentials", "status_code"),
    [
        (_gateway_role("tracecat-executor"), _OPENAI_FEDERATED, 403),
        (_gateway_role(), {"OPENAI_API_KEY": "sk-1"}, 400),
        (_gateway_role(), {"OPENAI_IDENTITY_PROVIDER_ID": "idp_1"}, 400),
    ],
)
async def test_internal_exchange_rejects(
    monkeypatch: pytest.MonkeyPatch,
    role: Role,
    credentials: dict[str, str],
    status_code: int,
) -> None:
    _patch_catalog_credentials(monkeypatch, credentials)

    with pytest.raises(HTTPException) as exc_info:
        await internal_router.exchange_federated_credentials(
            _internal_request(),
            role,
            internal_router.FederatedCredentialsRequest(
                provider="openai", catalog_id=uuid.uuid4()
            ),
        )
    assert exc_info.value.status_code == status_code


@pytest.mark.anyio
async def test_internal_exchange_reports_provider_failure(
    monkeypatch: pytest.MonkeyPatch, token_endpoint: _TokenEndpoint
) -> None:
    _patch_catalog_credentials(monkeypatch, _OPENAI_FEDERATED)
    token_endpoint.response = httpx.Response(503, text="down")

    with pytest.raises(HTTPException) as exc_info:
        await internal_router.exchange_federated_credentials(
            _internal_request(),
            _gateway_role(),
            internal_router.FederatedCredentialsRequest(
                provider="openai", catalog_id=uuid.uuid4()
            ),
        )
    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == {
        "provider": "OpenAI",
        "reason": "token endpoint returned 503: no error details",
        "retryable": True,
    }


def _patch_api(
    monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]
) -> list[httpx.Request]:
    requests: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    monkeypatch.setattr(
        client_module,
        "AuthenticatedAPIClient",
        lambda **_: httpx.AsyncClient(
            transport=httpx.MockTransport(record), base_url="http://api:8000"
        ),
    )
    return requests


@pytest.mark.anyio
async def test_gateway_client_returns_exchanged_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog_id = uuid.uuid4()
    requests = _patch_api(
        monkeypatch,
        lambda _: httpx.Response(
            200, json={"credentials": {"OPENAI_API_KEY": "exchanged"}}
        ),
    )

    credentials = await client_module.fetch_federated_credentials(
        role=_gateway_role(), provider="openai", catalog_id=catalog_id
    )

    assert credentials == {"OPENAI_API_KEY": "exchanged"}
    [request] = requests
    assert request.url.path == internal_router.FEDERATED_CREDENTIALS_PATH
    assert orjson.loads(request.content) == {
        "provider": "openai",
        "catalog_id": str(catalog_id),
    }


def _refuse(_: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("handler", "error", "retryable"),
    [
        (
            lambda _: httpx.Response(
                502,
                json={
                    "detail": {
                        "provider": "OpenAI",
                        "reason": "rule mismatch",
                        "retryable": False,
                    }
                },
            ),
            ProviderTokenExchangeError,
            False,
        ),
        (
            lambda _: httpx.Response(
                400,
                json={"detail": {"message": "bad", "field": "OPENAI_API_KEY"}},
            ),
            ProviderFederationSettingsError,
            None,
        ),
        (
            lambda _: httpx.Response(404, json={"detail": "missing"}),
            ProviderFederationSettingsError,
            None,
        ),
        (
            lambda _: httpx.Response(200, json={"credentials": None}),
            FederatedCredentialRouteError,
            None,
        ),
        (
            lambda _: httpx.Response(502, json={"detail": "Bad Gateway"}),
            FederatedCredentialRouteError,
            None,
        ),
        (
            lambda _: httpx.Response(403, json={"detail": "not enabled"}),
            AgentModelNotEnabledError,
            None,
        ),
        (
            lambda _: httpx.Response(500, text="boom"),
            FederatedCredentialRouteError,
            None,
        ),
        (
            lambda _: httpx.Response(401, json={}),
            FederatedCredentialRouteError,
            None,
        ),
        (_refuse, FederatedCredentialRouteError, None),
    ],
)
async def test_gateway_client_maps_failures(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], httpx.Response],
    error: type[Exception],
    retryable: bool | None,
) -> None:
    _patch_api(monkeypatch, handler)

    with pytest.raises(error) as exc_info:
        await client_module.fetch_federated_credentials(
            role=_gateway_role(), provider="openai", catalog_id=uuid.uuid4()
        )
    if retryable is not None:
        assert isinstance(exc_info.value, ProviderTokenExchangeError)
        assert exc_info.value.retryable is retryable


@pytest.mark.parametrize(
    ("provider", "stored", "submitted", "expected"),
    [
        (
            "openai",
            {"OPENAI_API_KEY": "sk-old"},
            {"OPENAI_API_KEY": "", **_OPENAI_FEDERATED},
            _OPENAI_FEDERATED,
        ),
        (
            "anthropic",
            {**_ANTHROPIC_FEDERATED, "ANTHROPIC_WORKSPACE_ID": "wrkspc_1"},
            {"ANTHROPIC_API_KEY": "sk-ant-new", "ANTHROPIC_FEDERATION_RULE_ID": ""},
            {"ANTHROPIC_API_KEY": "sk-ant-new"},
        ),
        (
            "openai",
            _OPENAI_FEDERATED,
            {"OPENAI_API_KEY": "sk-new", "OPENAI_SERVICE_ACCOUNT_ID": "sa_2"},
            {
                **_OPENAI_FEDERATED,
                "OPENAI_SERVICE_ACCOUNT_ID": "sa_2",
                "OPENAI_API_KEY": "sk-new",
            },
        ),
        (
            "azure_openai",
            {**_AZURE_FEDERATED, "AZURE_CLIENT_SECRET": "old"},
            {"AZURE_USE_WORKLOAD_IDENTITY": "true"},
            _AZURE_FEDERATED,
        ),
        (
            "openai",
            {"OPENAI_API_KEY": "sk-1"},
            {"OPENAI_API_KEY": ""},
            {"OPENAI_API_KEY": "sk-1"},
        ),
    ],
)
def test_update_drops_fields_of_the_replaced_auth_method(
    provider: str,
    stored: dict[str, str],
    submitted: dict[str, str],
    expected: dict[str, str],
) -> None:
    merged = stored | {k: v for k, v in submitted.items() if v}

    assert (
        credentials_module.drop_replaced_credentials(provider, merged, submitted)
        == expected
    )


def test_every_federated_provider_has_an_exchange() -> None:
    assert set(exchange_module._EXCHANGES) == set(credentials_module._FEDERATION_FIELDS)


@pytest.mark.anyio
async def test_azure_exchange_does_not_mask_unexpected_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeEntraCredential(error=RuntimeError("bug"))
    monkeypatch.setattr(exchange_module, "ClientAssertionCredential", lambda **_: fake)

    with pytest.raises(RuntimeError, match="bug"):
        await exchange_module.resolve_federated_credentials(
            "azure_ai",
            dict(_AZURE_FEDERATED),
            organization_id=ORG_ID,
            workspace_id=None,
        )
    assert fake.closed
