"""Unit tests for provider workload identity federation."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock

import httpx
import jwt
import orjson
import pytest
from azure.core.exceptions import ClientAuthenticationError, ServiceRequestError
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm
from pydantic import SecretStr

from tracecat.agent.config import PROVIDER_CREDENTIAL_CONFIGS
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
from tracecat.agent.schemas import ProviderAuthMethod
from tracecat.agent.service import AgentManagementService
from tracecat.auth.secrets import get_db_encryption_key
from tracecat.auth.signing_keys import SigningAlgorithm, load_signing_key
from tracecat.auth.types import InternalServiceID, Role
from tracecat.exceptions import (
    AgentModelNotEnabledError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.mcp.oidc import signing as mcp_signing
from tracecat.mcp.oidc.config import get_issuer_url as get_mcp_issuer_url
from tracecat.search.embeddings.selection import select_configuration
from tracecat.search.embeddings.types import EmbeddingProvider, ProviderConnection
from tracecat.secrets.encryption import encrypt_keyvalues
from tracecat.secrets.schemas import SecretKeyValue

ORG_ID = uuid.UUID("00000000-0000-4000-8000-000000000001")
WORKSPACE_ID = uuid.UUID("00000000-0000-4000-8000-000000000002")
_OPENAI_FEDERATED = {
    "OPENAI_IDENTITY_PROVIDER_ID": "idp_1",
    "OPENAI_SERVICE_ACCOUNT_ID": "sa_1",
}
_OPENAI_SETTINGS = credentials_module.OpenAIFederation(
    identity_provider_id="idp_1", service_account_id="sa_1"
)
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
def _stable_secret(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        "tracecat.auth.signing_keys.get_user_auth_secret", lambda: "test-secret"
    )
    load_signing_key.cache_clear()
    yield
    load_signing_key.cache_clear()


def _decode(
    token: str, audience: str, algorithm: SigningAlgorithm = "ES256"
) -> dict[str, Any]:
    return jwt.decode(
        token,
        key=issuer.get_signing_key(algorithm).private_key.public_key(),
        algorithms=[algorithm],
        audience=audience,
        issuer=issuer.get_issuer_url(),
    )


def _assertion(audience: str = "aud-1", algorithm: SigningAlgorithm = "ES256") -> str:
    return issuer.mint_assertion(
        organization_id=ORG_ID,
        workspace_id=WORKSPACE_ID,
        audience=audience,
        algorithm=algorithm,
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
    assert discovery.json()["id_token_signing_alg_values_supported"] == [
        "ES256",
        "RS256",
    ]
    assert jwks.json() == {
        "keys": [key.public_jwk for key in issuer.get_signing_keys()]
    }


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
    resolved = await exchange_module.exchange_openai(_OPENAI_SETTINGS, "jwt")

    assert resolved == exchange_module.ExchangedToken(token="exchanged", expires_in=600)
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
    settings = credentials_module.AnthropicFederation(
        organization_id="ant-org",
        federation_rule_id="fdrl_1",
        service_account_id="svac_1",
        workspace_id=anthropic_workspace_id,
    )
    resolved = await exchange_module.exchange_anthropic(settings, "jwt")

    assert resolved == exchange_module.ExchangedToken(token="exchanged", expires_in=600)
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
        await exchange_module.exchange_openai(_OPENAI_SETTINGS, "jwt")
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
        await exchange_module.exchange_openai(_OPENAI_SETTINGS, "jwt")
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
    ("provider", "auth_method", "credentials", "field", "message"),
    [
        (
            "openai",
            "workload_identity",
            {**_OPENAI_FEDERATED, "OPENAI_API_KEY": "sk-1"},
            "OPENAI_API_KEY",
            "OpenAI workload identity cannot be combined with OPENAI_API_KEY",
        ),
        (
            "openai",
            "workload_identity",
            {"OPENAI_IDENTITY_PROVIDER_ID": "idp_1"},
            "OPENAI_SERVICE_ACCOUNT_ID",
            "requires OPENAI_SERVICE_ACCOUNT_ID",
        ),
        (
            "openai",
            "workload_identity",
            {"OPENAI_IDENTITY_PROVIDER_ID": "", "OPENAI_SERVICE_ACCOUNT_ID": ""},
            "OPENAI_IDENTITY_PROVIDER_ID",
            "requires OPENAI_IDENTITY_PROVIDER_ID, OPENAI_SERVICE_ACCOUNT_ID",
        ),
        (
            "openai",
            "workload_identity",
            {**_OPENAI_FEDERATED, "OPENAI_BASE_URL": "https://proxy.example.com/v1"},
            "OPENAI_BASE_URL",
            "official base URL",
        ),
        (
            "anthropic",
            "workload_identity",
            {"ANTHROPIC_FEDERATION_RULE_ID": "fdrl_1"},
            "ANTHROPIC_ORGANIZATION_ID",
            "requires ANTHROPIC_ORGANIZATION_ID, ANTHROPIC_SERVICE_ACCOUNT_ID",
        ),
        (
            "azure_openai",
            "workload_identity",
            {"AZURE_USE_WORKLOAD_IDENTITY": "true", "AZURE_CLIENT_ID": "client"},
            "AZURE_TENANT_ID",
            "requires AZURE_TENANT_ID",
        ),
        (
            "azure_openai",
            "workload_identity",
            {**_AZURE_FEDERATED, "AZURE_CLIENT_SECRET": "s"},
            "AZURE_CLIENT_SECRET",
            "cannot be combined with AZURE_CLIENT_SECRET",
        ),
        (
            "openai",
            "api_key",
            {"OPENAI_API_KEY": ""},
            "OPENAI_API_KEY",
            "OpenAI requires an API key",
        ),
        (
            "azure_ai",
            "api_key",
            {"AZURE_TENANT_ID": "tenant"},
            "AZURE_API_KEY",
            "requires an API key, Entra token, or client secret",
        ),
    ],
)
def test_invalid_credential_settings_name_the_field(
    provider: str,
    auth_method: ProviderAuthMethod,
    credentials: dict[str, str],
    field: str,
    message: str,
) -> None:
    with pytest.raises(ProviderFederationSettingsError, match=message) as exc_info:
        credentials_module.validate_credential_settings(
            provider, auth_method, credentials
        )

    assert exc_info.value.field == field


@pytest.mark.parametrize(
    ("auth_method", "credentials"),
    [
        (
            "api_key",
            {"OPENAI_API_KEY": "sk-1", "OPENAI_BASE_URL": "https://proxy.example.com"},
        ),
        (
            "workload_identity",
            {**_OPENAI_FEDERATED, "OPENAI_BASE_URL": "https://api.openai.com/v1"},
        ),
        ("workload_identity", _OPENAI_FEDERATED),
    ],
)
def test_valid_settings_pass(
    auth_method: ProviderAuthMethod, credentials: dict[str, str]
) -> None:
    credentials_module.validate_credential_settings("openai", auth_method, credentials)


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

    assert resolved == exchange_module.FederatedCredentialsResult(
        credentials={"OPENAI_API_KEY": "exchanged"}, expires_in=600
    )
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

    assert resolved == exchange_module.FederatedCredentialsResult(
        credentials={"ANTHROPIC_API_KEY": "exchanged"}, expires_in=600
    )
    claims = _decode(
        token_endpoint.payload["assertion"], exchange_module.ANTHROPIC_AUDIENCE
    )
    assert claims["sub"] == f"organization:{ORG_ID}"


class _EntraToken:
    token = "entra-token"

    def __init__(self, expires_on: int | None = None) -> None:
        self.expires_on = (
            expires_on if expires_on is not None else int(time.time()) + 3600
        )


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

    monkeypatch.setattr("azure.identity.aio.ClientAssertionCredential", fake_credential)

    resolved = await exchange_module.resolve_federated_credentials(
        "azure_ai", dict(_AZURE_FEDERATED), organization_id=ORG_ID, workspace_id=None
    )

    assert resolved.credentials == {"AZURE_AD_TOKEN": "entra-token"}
    assert resolved.expires_in is not None and 3590 <= resolved.expires_in <= 3600
    [kwargs] = built
    assert (kwargs["tenant_id"], kwargs["client_id"]) == ("tenant", "client")
    claims = _decode(
        kwargs["func"](), exchange_module.AZURE_AUDIENCE, algorithm="RS256"
    )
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
    monkeypatch.setattr(
        "azure.identity.aio.ClientAssertionCredential", lambda **_: fake
    )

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
    def connection(
        provider: EmbeddingProvider, keys: dict[str, str]
    ) -> ProviderConnection:
        return ProviderConnection(
            provider=provider,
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


def _gateway_role(service_id: InternalServiceID = "tracecat-llm-gateway") -> Role:
    return Role(
        type="service",
        service_id=service_id,
        workspace_id=WORKSPACE_ID,
        organization_id=ORG_ID,
    )


def _patch_catalog_credentials(
    monkeypatch: pytest.MonkeyPatch, credentials: dict[str, str]
) -> None:
    class _CatalogService:
        async def get_catalog_credentials(
            self, _: uuid.UUID, *, expected_provider: str | None = None
        ) -> dict[str, str]:
            del expected_provider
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
    assert response.expires_in == 600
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
async def test_internal_exchange_types_model_access_denial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _CatalogService:
        async def get_catalog_credentials(
            self, _: uuid.UUID, *, expected_provider: str | None = None
        ) -> dict[str, str]:
            del expected_provider
            raise AgentModelNotEnabledError("Catalog row is not enabled")

    @asynccontextmanager
    async def with_session(**_: object) -> AsyncIterator[_CatalogService]:
        yield _CatalogService()

    monkeypatch.setattr(
        internal_router.AgentManagementService, "with_session", with_session
    )

    with pytest.raises(HTTPException) as exc_info:
        await internal_router.exchange_federated_credentials(
            _internal_request(),
            _gateway_role(),
            internal_router.FederatedCredentialsRequest(
                provider="openai", catalog_id=uuid.uuid4()
            ),
        )
    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == {
        "kind": "model_not_enabled",
        "message": "Catalog row is not enabled",
    }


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
            200,
            json={"credentials": {"OPENAI_API_KEY": "exchanged"}, "expires_in": 600},
        ),
    )

    exchanged = await client_module.fetch_federated_credentials(
        role=_gateway_role(), provider="openai", catalog_id=catalog_id
    )

    assert exchanged.credentials == {"OPENAI_API_KEY": "exchanged"}
    assert exchanged.expires_in == 600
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
            lambda _: httpx.Response(
                404,
                json={
                    "detail": {
                        "kind": "credentials_not_found",
                        "message": "No provider credentials",
                    }
                },
            ),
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
            lambda _: httpx.Response(
                403,
                json={"detail": {"kind": "model_not_enabled", "message": "off"}},
            ),
            AgentModelNotEnabledError,
            None,
        ),
        (
            lambda _: httpx.Response(403, json={"detail": "Not allowed"}),
            FederatedCredentialRouteError,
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


@pytest.mark.anyio
async def test_every_federated_provider_has_an_exchange(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    providers = set(credentials_module._FEDERATION_FIELDS)
    assert set(exchange_module._AUDIENCES) == providers
    assert set(exchange_module._SIGNING_ALGORITHMS) == providers
    assert set(exchange_module._TOKEN_FIELDS) == providers

    sample_credentials: dict[str, dict[str, str]] = {
        "openai": dict(_OPENAI_FEDERATED),
        "anthropic": dict(_ANTHROPIC_FEDERATED),
        "azure_openai": dict(_AZURE_FEDERATED),
        "azure_ai": dict(_AZURE_FEDERATED),
    }
    assert set(sample_credentials) == providers

    monkeypatch.setattr(
        exchange_module,
        "exchange_openai",
        AsyncMock(
            return_value=exchange_module.ExchangedToken(
                token="tok-openai", expires_in=600
            )
        ),
    )
    monkeypatch.setattr(
        exchange_module,
        "exchange_anthropic",
        AsyncMock(
            return_value=exchange_module.ExchangedToken(
                token="tok-anthropic", expires_in=60
            )
        ),
    )
    monkeypatch.setattr(
        exchange_module,
        "exchange_azure",
        AsyncMock(
            return_value=exchange_module.ExchangedToken(
                token="tok-azure", expires_in=3600
            )
        ),
    )

    for provider in providers:
        resolved = await exchange_module.resolve_federated_credentials(
            provider,
            sample_credentials[provider],
            organization_id=ORG_ID,
            workspace_id=WORKSPACE_ID,
        )
        assert list(resolved.credentials) == [exchange_module._TOKEN_FIELDS[provider]]


@pytest.mark.anyio
async def test_azure_exchange_does_not_mask_unexpected_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeEntraCredential(error=RuntimeError("bug"))
    monkeypatch.setattr(
        "azure.identity.aio.ClientAssertionCredential", lambda **_: fake
    )

    with pytest.raises(RuntimeError, match="bug"):
        await exchange_module.resolve_federated_credentials(
            "azure_ai",
            dict(_AZURE_FEDERATED),
            organization_id=ORG_ID,
            workspace_id=None,
        )
    assert fake.closed


@pytest.mark.parametrize(
    ("provider", "expected"),
    [
        (
            "openai",
            {
                "OPENAI_API_KEY": "api_key",
                "OPENAI_IDENTITY_PROVIDER_ID": "workload_identity",
                "OPENAI_SERVICE_ACCOUNT_ID": "workload_identity",
                "OPENAI_BASE_URL": None,
            },
        ),
        (
            "anthropic",
            {
                "ANTHROPIC_API_KEY": "api_key",
                "ANTHROPIC_ORGANIZATION_ID": "workload_identity",
                "ANTHROPIC_FEDERATION_RULE_ID": "workload_identity",
                "ANTHROPIC_SERVICE_ACCOUNT_ID": "workload_identity",
                "ANTHROPIC_WORKSPACE_ID": "workload_identity",
                "ANTHROPIC_BASE_URL": None,
            },
        ),
        (
            "azure_openai",
            {
                "AZURE_API_KEY": "api_key",
                "AZURE_AD_TOKEN": "api_key",
                "AZURE_TENANT_ID": None,
                "AZURE_CLIENT_ID": None,
                "AZURE_CLIENT_SECRET": "api_key",
                "AZURE_API_BASE": None,
            },
        ),
    ],
)
def test_field_auth_methods_follow_federation_fields(
    provider: str, expected: dict[str, ProviderAuthMethod | None]
) -> None:
    tags = {
        key: credentials_module.field_auth_method(provider, key)
        for key in (field.key for field in PROVIDER_CREDENTIAL_CONFIGS[provider].fields)
    }

    assert tags.items() >= expected.items()


def test_providers_without_workload_identity_have_no_field_auth_methods() -> None:
    for provider, config in PROVIDER_CREDENTIAL_CONFIGS.items():
        if credentials_module.supports_workload_identity(provider):
            continue
        assert all(
            credentials_module.field_auth_method(provider, field.key) is None
            for field in config.fields
        ), provider


@pytest.mark.parametrize(
    ("provider", "auth_method", "credentials", "expected"),
    [
        (
            "openai",
            "workload_identity",
            {
                "OPENAI_API_KEY": "sk-1",
                "OPENAI_BASE_URL": "https://eu.api.openai.com/v1",
                **_OPENAI_FEDERATED,
            },
            {"OPENAI_BASE_URL": "https://eu.api.openai.com/v1", **_OPENAI_FEDERATED},
        ),
        (
            "anthropic",
            "api_key",
            {**_ANTHROPIC_FEDERATED, "ANTHROPIC_API_KEY": "sk-ant"},
            {"ANTHROPIC_API_KEY": "sk-ant"},
        ),
        (
            "azure_ai",
            "workload_identity",
            {"AZURE_TENANT_ID": "tenant", "AZURE_CLIENT_SECRET": "secret"},
            {"AZURE_TENANT_ID": "tenant", "AZURE_USE_WORKLOAD_IDENTITY": "true"},
        ),
        (
            "azure_openai",
            "api_key",
            {**_AZURE_FEDERATED, "AZURE_CLIENT_SECRET": "secret"},
            {
                "AZURE_TENANT_ID": "tenant",
                "AZURE_CLIENT_ID": "client",
                "AZURE_CLIENT_SECRET": "secret",
                "AZURE_USE_WORKLOAD_IDENTITY": "false",
            },
        ),
    ],
)
def test_apply_auth_method_keeps_only_its_fields(
    provider: str,
    auth_method: ProviderAuthMethod,
    credentials: dict[str, str],
    expected: dict[str, str],
) -> None:
    assert (
        credentials_module.apply_auth_method(provider, auth_method, credentials)
        == expected
    )


def test_apply_auth_method_on_providers_without_workload_identity() -> None:
    credentials = {"GEMINI_API_KEY": "key"}

    assert (
        credentials_module.apply_auth_method("gemini", "api_key", credentials)
        == credentials
    )
    with pytest.raises(ProviderFederationSettingsError):
        credentials_module.apply_auth_method("gemini", "workload_identity", credentials)


def _setup_service(organization_id: uuid.UUID = ORG_ID) -> AgentManagementService:
    role = Role(
        type="service",
        service_id="tracecat-api",
        workspace_id=None,
        organization_id=organization_id,
        scopes=frozenset({"agent:read"}),
    )
    return AgentManagementService(AsyncMock(), role=role)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("provider", "audience", "algorithm"),
    [
        ("openai", exchange_module.OPENAI_AUDIENCE, "ES256"),
        ("anthropic", exchange_module.ANTHROPIC_AUDIENCE, "ES256"),
        ("azure_openai", exchange_module.AZURE_AUDIENCE, "RS256"),
        ("azure_ai", exchange_module.AZURE_AUDIENCE, "RS256"),
    ],
)
async def test_workload_identity_setup_matches_minted_assertions(
    provider: str, audience: str, algorithm: SigningAlgorithm
) -> None:
    setup = await _setup_service().get_workload_identity_setup(provider)
    claims = _decode(_assertion(audience, algorithm), audience, algorithm)

    assert setup.issuer_url == claims["iss"]
    assert setup.subject == claims["sub"]
    assert setup.audience == audience
    assert setup.jwks_keys == [issuer.get_signing_key(algorithm).public_jwk]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("provider", "error"),
    [
        ("gemini", ProviderFederationSettingsError),
        ("not-a-provider", TracecatNotFoundError),
    ],
)
async def test_workload_identity_setup_rejects_other_providers(
    provider: str, error: type[Exception]
) -> None:
    with pytest.raises(error):
        await _setup_service().get_workload_identity_setup(provider)


@pytest.mark.anyio
async def test_azure_exchange_timeout_is_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _HangingEntraCredential(_FakeEntraCredential):
        async def get_token(self, *_: str) -> _EntraToken:
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

    fake = _HangingEntraCredential()
    monkeypatch.setattr(
        "azure.identity.aio.ClientAssertionCredential", lambda **_: fake
    )
    monkeypatch.setattr(exchange_module, "_EXCHANGE_TIMEOUT_SECONDS", 0.01)

    with pytest.raises(ProviderTokenExchangeError, match="timed out") as exc_info:
        await exchange_module.resolve_federated_credentials(
            "azure_openai",
            dict(_AZURE_FEDERATED),
            organization_id=ORG_ID,
            workspace_id=None,
        )
    assert exc_info.value.retryable
    assert fake.closed


def test_federated_save_rejects_a_custom_base_url() -> None:
    credentials = credentials_module.apply_auth_method(
        "anthropic",
        "workload_identity",
        {**_ANTHROPIC_FEDERATED, "ANTHROPIC_BASE_URL": "https://proxy.example.com"},
    )

    with pytest.raises(ProviderFederationSettingsError) as exc_info:
        credentials_module.validate_credential_settings(
            "anthropic", "workload_identity", credentials
        )

    assert exc_info.value.field == "ANTHROPIC_BASE_URL"


@pytest.mark.parametrize(
    ("provider", "credentials", "expected"),
    [
        (
            "openai",
            _OPENAI_FEDERATED,
            credentials_module.OpenAIFederation(
                identity_provider_id="idp_1", service_account_id="sa_1"
            ),
        ),
        (
            "anthropic",
            {**_ANTHROPIC_FEDERATED, "ANTHROPIC_WORKSPACE_ID": ""},
            credentials_module.AnthropicFederation(
                organization_id="ant-org",
                federation_rule_id="fdrl_1",
                service_account_id="svac_1",
                workspace_id=None,
            ),
        ),
        (
            "azure_ai",
            _AZURE_FEDERATED,
            credentials_module.AzureFederation(tenant_id="tenant", client_id="client"),
        ),
    ],
)
def test_parse_federation_settings_returns_typed_settings(
    provider: str,
    credentials: dict[str, str],
    expected: credentials_module.FederationSettings,
) -> None:
    assert (
        credentials_module.parse_federation_settings(provider, credentials) == expected
    )


@pytest.mark.anyio
async def test_gateway_client_maps_untyped_404_to_route_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_api(monkeypatch, lambda _: httpx.Response(404, json={"detail": "Not Found"}))

    with pytest.raises(FederatedCredentialRouteError):
        await client_module.fetch_federated_credentials(
            role=_gateway_role(), provider="openai", catalog_id=uuid.uuid4()
        )


@pytest.mark.anyio
async def test_internal_exchange_types_missing_credentials_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _EmptyCatalogService:
        async def get_catalog_credentials(
            self, _: uuid.UUID, *, expected_provider: str | None = None
        ) -> dict[str, str] | None:
            del expected_provider
            return None

    @asynccontextmanager
    async def with_session(**_: object) -> AsyncIterator[_EmptyCatalogService]:
        yield _EmptyCatalogService()

    monkeypatch.setattr(
        internal_router.AgentManagementService, "with_session", with_session
    )

    with pytest.raises(HTTPException) as exc_info:
        await internal_router.exchange_federated_credentials(
            _internal_request(),
            _gateway_role(),
            internal_router.FederatedCredentialsRequest(
                provider="openai", catalog_id=uuid.uuid4()
            ),
        )
    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == {
        "kind": "credentials_not_found",
        "message": "No provider credentials",
    }


@pytest.mark.anyio
async def test_internal_exchange_passes_expected_provider_and_rejects_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_providers: list[str | None] = []

    class _MismatchCatalogService:
        async def get_catalog_credentials(
            self, _: uuid.UUID, *, expected_provider: str | None = None
        ) -> dict[str, str] | None:
            seen_providers.append(expected_provider)
            raise TracecatValidationError(
                "Catalog row is for azure_openai, not azure_ai"
            )

    @asynccontextmanager
    async def with_session(**_: object) -> AsyncIterator[_MismatchCatalogService]:
        yield _MismatchCatalogService()

    monkeypatch.setattr(
        internal_router.AgentManagementService, "with_session", with_session
    )

    with pytest.raises(HTTPException) as exc_info:
        await internal_router.exchange_federated_credentials(
            _internal_request(),
            _gateway_role(),
            internal_router.FederatedCredentialsRequest(
                provider="azure_ai", catalog_id=uuid.uuid4()
            ),
        )
    assert seen_providers == ["azure_ai"]
    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == {
        "message": "Catalog row is for azure_openai, not azure_ai",
        "field": "",
    }


@pytest.mark.anyio
async def test_azure_federation_signs_assertion_with_rs256(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeEntraCredential()
    built: list[dict[str, Any]] = []

    def fake_credential(**kwargs: Any) -> _FakeEntraCredential:
        built.append(kwargs)
        return fake

    monkeypatch.setattr("azure.identity.aio.ClientAssertionCredential", fake_credential)

    await exchange_module.resolve_federated_credentials(
        "azure_openai",
        dict(_AZURE_FEDERATED),
        organization_id=ORG_ID,
        workspace_id=None,
    )

    [kwargs] = built
    assertion = kwargs["func"]()
    header = jwt.get_unverified_header(assertion)
    assert header["alg"] == "RS256"

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    discovery = client.get(
        "/oauth/llm-federation/.well-known/openid-configuration"
    ).json()
    assert "RS256" in discovery["id_token_signing_alg_values_supported"]
    jwks_keys = client.get("/oauth/llm-federation/.well-known/jwks.json").json()["keys"]
    rsa_keys = [key for key in jwks_keys if key["alg"] == "RS256"]
    assert len(rsa_keys) == 1
    assert header["kid"] == rsa_keys[0]["kid"]
    public_key = RSAAlgorithm.from_jwk(orjson.dumps(rsa_keys[0]).decode())
    assert isinstance(public_key, RSAPublicKey)
    claims = jwt.decode(
        assertion,
        key=public_key,
        algorithms=["RS256"],
        audience=exchange_module.AZURE_AUDIENCE,
        issuer=issuer.get_issuer_url(),
    )
    assert claims["sub"] == f"organization:{ORG_ID}"


@pytest.mark.anyio
async def test_exchange_preserves_zero_expires_in_and_omits_secrets_from_repr(
    token_endpoint: _TokenEndpoint,
) -> None:
    token_endpoint.response = httpx.Response(
        200, json={"access_token": "secret-tok-value", "expires_in": 0}
    )

    exchanged = await exchange_module.exchange_openai(_OPENAI_SETTINGS, "jwt")
    resolved = await exchange_module.resolve_federated_credentials(
        "openai",
        dict(_OPENAI_FEDERATED),
        organization_id=ORG_ID,
        workspace_id=None,
    )

    assert exchanged.expires_in == 0
    assert resolved.expires_in == 0
    assert "secret-tok-value" not in repr(exchanged)
    assert "secret-tok-value" not in repr(resolved)
