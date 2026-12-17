from __future__ import annotations

import base64
import hashlib
import json
import time
import uuid
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric import rsa
from fastmcp import FastMCP
from fastmcp.server.auth import AccessToken, MultiAuth
from fastmcp.server.auth.cimd import CIMDDocument
from fastmcp.server.auth.middleware import RequireAuthMiddleware
from fastmcp.server.auth.oauth_proxy.models import (
    ClientCode,
    OAuthTransaction,
    ProxyDCRClient,
)
from fastmcp.server.auth.ssrf import SSRFFetchResponse
from jwt.algorithms import RSAAlgorithm
from key_value.aio.stores.memory import MemoryStore
from mcp.server.auth.provider import AuthorizationParams
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyHttpUrl, AnyUrl
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.routing import Route
from starlette.testclient import TestClient
from starlette.types import Receive, Scope, Send

from tracecat.audit.enums import AuditEventStatus
from tracecat.auth import ip_allowlist_enforcement
from tracecat.auth.ip_allowlist import (
    IP_ALLOWLIST_DENIED_DETAIL,
    OrgIPAllowlist,
    compile_allowlist,
)
from tracecat.auth.types import Role
from tracecat.contexts import RequestAuditContext, ctx_request_audit
from tracecat.mcp import auth as mcp_auth
from tracecat.mcp.personal_access_tokens.constants import MCP_PAT_PREFIX
from tracecat.mcp.personal_access_tokens.types import MCPPATIdentity

type AsyncLookup = Callable[..., Awaitable[object]]


@pytest.fixture(autouse=True)
def org_ip_allowlists(monkeypatch: pytest.MonkeyPatch) -> dict[str, OrgIPAllowlist]:
    """Serve org IP allowlists from memory; unlisted orgs are not enforced."""
    state: dict[str, OrgIPAllowlist] = {}

    async def _get_org_ip_allowlist(organization_id: uuid.UUID) -> OrgIPAllowlist:
        return state.get(
            str(organization_id), OrgIPAllowlist(enabled=False, networks=())
        )

    monkeypatch.setattr(
        ip_allowlist_enforcement, "get_org_ip_allowlist", _get_org_ip_allowlist
    )
    return state


def client_ip(ip: str) -> None:
    """Attribute the current MCP tool call to a client IP."""
    ctx_request_audit.set(RequestAuditContext(client_ip=ip, user_agent=None))


def _mock_oidc_discovery_config(
    *, scopes_supported: list[str] | None = None
) -> MagicMock:
    config = MagicMock()
    config.issuer = "https://issuer.example.com"
    config.authorization_endpoint = "https://issuer.example.com/oauth2/authorize"
    config.token_endpoint = "https://issuer.example.com/oauth2/token"
    config.jwks_uri = "https://issuer.example.com/.well-known/jwks.json"
    config.userinfo_endpoint = "https://issuer.example.com/oauth2/userinfo"
    config.scopes_supported = scopes_supported
    config.service_documentation = None
    config.revocation_endpoint = None
    return config


def _build_test_auth(
    monkeypatch: pytest.MonkeyPatch,
    *,
    enable_refresh_tokens: bool = True,
) -> mcp_auth.OIDCProxy:
    monkeypatch.setattr(mcp_auth, "TRACECAT__PUBLIC_APP_URL", "https://mcp.example.com")
    # Mock the internal OIDC issuer config used by _create_oidc_auth
    monkeypatch.setattr(mcp_auth, "INTERNAL_CLIENT_ID", "tracecat-mcp-oidc-internal")
    monkeypatch.setattr(
        mcp_auth,
        "get_internal_client_secret",
        lambda: "test-client-secret",
    )
    monkeypatch.setattr(
        mcp_auth,
        "get_internal_discovery_url",
        lambda: "https://issuer.example.com/.well-known/openid-configuration",
    )
    # Use in-memory store instead of Redis for tests
    monkeypatch.setattr(
        "tracecat.config.TRACECAT__DB_ENCRYPTION_KEY",
        Fernet.generate_key().decode() if enable_refresh_tokens else "",
    )
    monkeypatch.setattr(mcp_auth, "create_redis_client", lambda *a, **kw: MagicMock())

    def _patched_create_oidc_auth(
        _orig=mcp_auth._create_oidc_auth,
    ) -> mcp_auth.OIDCProxy:
        """Wrap _create_oidc_auth to inject an in-memory client_storage."""
        with (
            patch.object(
                mcp_auth.OIDCProxy,
                "get_oidc_configuration",
                return_value=_mock_oidc_discovery_config(),
            ),
            patch(
                "tracecat.mcp.auth.RedisStore",
                return_value=MemoryStore(),
            ),
            patch(
                "tracecat.mcp.auth.PrefixCollectionsWrapper",
                side_effect=lambda store, **kw: store,
            ),
        ):
            return _orig()

    auth = _patched_create_oidc_auth()
    assert isinstance(auth, mcp_auth.OIDCProxy)
    return auth


def _build_test_client(
    monkeypatch: pytest.MonkeyPatch,
    *,
    enable_refresh_tokens: bool = True,
) -> TestClient:
    auth = _build_test_auth(monkeypatch, enable_refresh_tokens=enable_refresh_tokens)
    mcp = FastMCP("test", auth=auth)
    app = mcp.http_app(path="/mcp", transport="streamable-http")
    return TestClient(app)


def test_oidc_consent_html_escapes_values() -> None:
    page = mcp_auth._build_oidc_consent_html(
        client_id='client-"one"',
        redirect_uri="http://localhost:3333/cb?x=<x>",
        scopes=["openid", 'profile"admin"'],
        txn_id='txn-"id"',
        csrf_token='csrf-"token"',
    )

    assert "Authorize MCP client" in page
    assert "client-&quot;one&quot;" in page
    assert "http://localhost:3333/cb?x=&lt;x&gt;" in page
    assert "profile&quot;admin&quot;" in page
    assert 'name="txn_id" value="txn-&quot;id&quot;"' in page
    assert 'name="csrf_token" value="csrf-&quot;token&quot;"' in page
    assert 'aria-label="Tracecat"' in page


def test_create_mcp_auth_uses_oidc_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = _build_test_auth(monkeypatch)

    assert isinstance(auth, mcp_auth.OIDCProxy)
    assert getattr(auth, "_fallback_access_token_expiry_seconds", None) == 24 * 60 * 60


def test_create_mcp_auth_wraps_oidc_with_mcp_pat_verifier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    oidc_auth = _build_test_auth(monkeypatch)
    monkeypatch.setattr(mcp_auth, "_create_oidc_auth", lambda: oidc_auth)

    auth = mcp_auth.create_mcp_auth()

    assert isinstance(auth, MultiAuth)
    assert auth.server is oidc_auth
    assert any(
        isinstance(verifier, mcp_auth.MCPPATTokenVerifier)
        for verifier in auth.verifiers
    )


def test_metadata_advertises_private_key_jwt_and_public_client_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _build_test_client(monkeypatch)

    response = client.get("/.well-known/oauth-authorization-server")

    assert response.status_code == 200
    payload = response.json()
    assert payload["authorization_endpoint"] == "https://mcp.example.com/authorize"
    assert payload["token_endpoint"] == "https://mcp.example.com/token"
    assert payload["registration_endpoint"] == "https://mcp.example.com/register"
    assert payload["scopes_supported"] == [
        "openid",
        "profile",
        "email",
        "offline_access",
    ]
    # Pin the exact set so a FastMCP upgrade that adds or drops a method fails CI.
    assert set(payload["token_endpoint_auth_methods_supported"]) == {
        "none",
        "private_key_jwt",
    }


def test_create_mcp_auth_metadata_preserves_upstream_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = _build_test_auth(monkeypatch)
    upstream_app = Starlette(routes=mcp_auth.OIDCProxy.get_routes(auth))
    upstream_client = TestClient(upstream_app)
    client = TestClient(
        FastMCP("test", auth=auth).http_app(path="/mcp", transport="streamable-http")
    )

    upstream_metadata = upstream_client.get("/.well-known/oauth-authorization-server")
    metadata_response = client.get("/.well-known/oauth-authorization-server")

    assert upstream_metadata.status_code == 200
    assert metadata_response.status_code == 200

    upstream_payload = upstream_metadata.json()
    payload = metadata_response.json()
    assert payload["client_id_metadata_document_supported"] is True
    assert payload == upstream_payload


def test_create_mcp_auth_metadata_omits_refresh_scope_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _build_test_client(monkeypatch, enable_refresh_tokens=False)

    response = client.get("/.well-known/oauth-authorization-server")

    assert response.status_code == 200
    payload = response.json()
    assert payload["scopes_supported"] == ["openid", "profile", "email"]


def test_create_mcp_auth_protected_resource_metadata_uses_mcp_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _build_test_client(monkeypatch)

    response = client.get("/.well-known/oauth-protected-resource/mcp")

    assert response.status_code == 200
    payload = response.json()
    assert payload["resource"] == "https://mcp.example.com/mcp"
    assert payload["authorization_servers"] == ["https://mcp.example.com/"]
    assert payload["scopes_supported"] == [
        "openid",
        "profile",
        "email",
        "offline_access",
    ]


def test_create_mcp_auth_registration_defaults_scope_without_refresh_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _build_test_client(monkeypatch, enable_refresh_tokens=False)

    registration_response = client.post(
        "/register",
        json={
            "client_name": "codex-test",
            "redirect_uris": ["http://localhost:3333/callback"],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        },
    )

    assert registration_response.status_code == 201
    registration = registration_response.json()
    assert registration["scope"] == "openid profile email"


@pytest.mark.parametrize(
    "requested_auth_method",
    [None, "none", "client_secret_post", "client_secret_basic"],
)
def test_create_mcp_auth_metadata_matches_public_client_registration(
    monkeypatch: pytest.MonkeyPatch,
    requested_auth_method: str | None,
) -> None:
    client = _build_test_client(monkeypatch)

    metadata_response = client.get("/.well-known/oauth-authorization-server")
    assert metadata_response.status_code == 200
    metadata = metadata_response.json()

    request_body = {
        "client_name": "codex-test",
        "redirect_uris": ["http://localhost:3333/callback"],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
    }
    if requested_auth_method is not None:
        request_body["token_endpoint_auth_method"] = requested_auth_method
    registration_response = client.post("/register", json=request_body)

    assert registration_response.status_code == 201
    registration = registration_response.json()
    assert registration["token_endpoint_auth_method"] == "none"
    assert registration.get("client_secret") is None
    assert registration["application_type"] == "native"
    assert registration["scope"] == "openid profile email offline_access"
    assert (
        registration["token_endpoint_auth_method"]
        in metadata["token_endpoint_auth_methods_supported"]
    )


def test_create_mcp_auth_registration_accepts_platform_oidc_scopes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _build_test_client(monkeypatch)

    registration_response = client.post(
        "/register",
        json={
            "client_name": "codex-test",
            "redirect_uris": ["http://localhost:3333/callback"],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "scope": "openid profile email offline_access",
        },
    )

    assert registration_response.status_code == 201
    registration = registration_response.json()
    assert registration["scope"] == "openid profile email offline_access"


def test_create_mcp_auth_registration_merges_oidc_scopes_into_partial_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Clients that register with a partial scope set are accepted."""
    client = _build_test_client(monkeypatch)

    registration_response = client.post(
        "/register",
        json={
            "client_name": "claude-web",
            "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "scope": "openid",
        },
    )

    assert registration_response.status_code == 201
    registration = registration_response.json()
    assert registration["scope"] == "openid"


def test_remove_scope_removes_only_target_scope() -> None:
    scopes = ["openid", "offline_access", "email"]
    assert mcp_auth.remove_scope(scopes, "offline_access") == ["openid", "email"]


@pytest.mark.parametrize(
    ("scopes_supported", "expected"),
    [
        pytest.param(None, True, id="provider-metadata-missing"),
        pytest.param([], False, id="no-scopes-advertised"),
        pytest.param(["openid", "offline_access"], True, id="scope-supported"),
        pytest.param(["openid", "profile", "email"], False, id="scope-not-supported"),
    ],
)
def test_supports_refresh_scope(
    scopes_supported: list[str] | None, expected: bool
) -> None:
    assert mcp_auth.supports_refresh_scope(scopes_supported) is expected


@pytest.mark.anyio
async def test_create_mcp_auth_authorize_includes_platform_oidc_scopes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    async def _capture_authorize(self, client, params):
        captured["client"] = client
        captured["params"] = params
        return "https://issuer.example.com/oauth2/authorize?state=txn"

    with patch.object(mcp_auth.OIDCProxy, "authorize", _capture_authorize):
        auth = _build_test_auth(monkeypatch)
        client = OAuthClientInformationFull(
            client_id="cursor-client",
            redirect_uris=[AnyUrl("cursor://anysphere.cursor-mcp/oauth/callback")],
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            token_endpoint_auth_method="none",
        )
        params = AuthorizationParams(
            state="txn",
            scopes=["custom:scope"],
            code_challenge="challenge",
            redirect_uri=AnyUrl("cursor://anysphere.cursor-mcp/oauth/callback"),
            redirect_uri_provided_explicitly=True,
            resource="https://mcp.example.com/mcp",
        )

        await auth.authorize(client, params)

    forwarded = captured["params"]
    assert isinstance(forwarded, AuthorizationParams)
    assert forwarded.scopes == [
        "custom:scope",
        "openid",
        "profile",
        "email",
        "offline_access",
    ]


@pytest.mark.anyio
async def test_create_mcp_auth_authorize_merges_required_scopes_into_custom(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Authorize merges required OIDC scopes even when client only asks for custom."""
    captured: dict[str, object] = {}

    async def _capture_authorize(self, client, params):
        captured["params"] = params
        return "https://issuer.example.com/oauth2/authorize?state=txn"

    with patch.object(mcp_auth.OIDCProxy, "authorize", _capture_authorize):
        auth = _build_test_auth(monkeypatch)
        client = OAuthClientInformationFull(
            client_id="codex-client",
            redirect_uris=[AnyUrl("http://localhost:3333/callback")],
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            token_endpoint_auth_method="none",
        )
        params = AuthorizationParams(
            state="txn",
            scopes=["custom:scope"],
            code_challenge="challenge",
            redirect_uri=AnyUrl("http://localhost:3333/callback"),
            redirect_uri_provided_explicitly=True,
            resource="https://mcp.example.com/mcp",
        )

        await auth.authorize(client, params)

    forwarded = captured["params"]
    assert isinstance(forwarded, AuthorizationParams)
    assert forwarded.scopes is not None
    assert forwarded.scopes == [
        "custom:scope",
        "openid",
        "profile",
        "email",
        "offline_access",
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("requested_scopes", "enable_refresh_tokens", "expected_scopes"),
    [
        pytest.param(
            None,
            True,
            ["openid", "profile", "email", "offline_access"],
            id="no-scope-refresh-enabled",
        ),
        pytest.param(
            [],
            True,
            ["openid", "profile", "email", "offline_access"],
            id="empty-scope-refresh-enabled",
        ),
        pytest.param(
            ["openid", "offline_access"],
            True,
            ["openid", "offline_access", "profile", "email"],
            id="explicit-offline-access-not-duplicated",
        ),
        pytest.param(
            None,
            False,
            ["openid", "profile", "email"],
            id="no-scope-refresh-disabled",
        ),
    ],
)
async def test_create_mcp_auth_authorize_requests_offline_access_by_default(
    monkeypatch: pytest.MonkeyPatch,
    requested_scopes: list[str] | None,
    enable_refresh_tokens: bool,
    expected_scopes: list[str],
) -> None:
    """Clients that omit ``offline_access`` still get a refresh token upstream."""
    captured: dict[str, object] = {}

    async def _capture_authorize(self, client, params):
        captured["params"] = params
        return "https://issuer.example.com/oauth2/authorize?state=txn"

    with patch.object(mcp_auth.OIDCProxy, "authorize", _capture_authorize):
        auth = _build_test_auth(
            monkeypatch, enable_refresh_tokens=enable_refresh_tokens
        )
        client = OAuthClientInformationFull(
            client_id="scopeless-client",
            redirect_uris=[AnyUrl("http://localhost:3333/callback")],
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            token_endpoint_auth_method="none",
        )
        params = AuthorizationParams(
            state="txn",
            scopes=requested_scopes,
            code_challenge="challenge",
            redirect_uri=AnyUrl("http://localhost:3333/callback"),
            redirect_uri_provided_explicitly=True,
            resource="https://mcp.example.com/mcp",
        )

        await auth.authorize(client, params)

    forwarded = captured["params"]
    assert isinstance(forwarded, AuthorizationParams)
    assert forwarded.scopes == expected_scopes


@pytest.mark.anyio
async def test_create_mcp_auth_get_client_allows_cimd_loopback_port_variation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = _build_test_auth(monkeypatch)
    client_id = "https://client.example.com/.well-known/oauth-client.json"
    cimd_client = ProxyDCRClient(
        client_id=client_id,
        client_secret=None,
        redirect_uris=None,
        grant_types=["authorization_code", "refresh_token"],
        scope="openid profile email offline_access",
        token_endpoint_auth_method="none",
        cimd_document=CIMDDocument(
            client_id=AnyHttpUrl(client_id),
            redirect_uris=["http://localhost/callback"],
        ),
    )

    async def _get_client(self, incoming_client_id: str) -> ProxyDCRClient:
        assert incoming_client_id == client_id
        return cimd_client

    monkeypatch.setattr(mcp_auth.OIDCProxy, "get_client", _get_client)

    client = await auth.get_client(client_id)

    assert client is not None
    validated = client.validate_redirect_uri(AnyUrl("http://localhost:52175/callback"))
    assert str(validated) == "http://localhost:52175/callback"


@pytest.mark.anyio
async def test_create_mcp_auth_get_client_merges_required_scopes_for_partial_dcr_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = _build_test_auth(monkeypatch)
    client_id = "partial-scope-client"
    dcr_client = ProxyDCRClient(
        client_id=client_id,
        client_secret=None,
        redirect_uris=[AnyUrl("http://localhost:3333/callback")],
        grant_types=["authorization_code", "refresh_token"],
        scope="openid",
        token_endpoint_auth_method="none",
    )

    async def _get_client(self, incoming_client_id: str) -> ProxyDCRClient:
        assert incoming_client_id == client_id
        return dcr_client

    monkeypatch.setattr(mcp_auth.OIDCProxy, "get_client", _get_client)

    client = await auth.get_client(client_id)

    assert client is not None
    assert client.scope == "openid profile email"
    assert client.validate_scope("openid") == ["openid"]


@pytest.mark.anyio
async def test_create_mcp_auth_get_client_defaults_cimd_scope_with_offline_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = _build_test_auth(monkeypatch)
    client_id = "https://client.example.com/.well-known/oauth-client.json"

    async def _fetch(_client_id_url: str) -> CIMDDocument:
        return CIMDDocument(
            client_id=AnyHttpUrl(client_id),
            client_name="Claude Code",
            redirect_uris=["http://localhost/callback"],
            token_endpoint_auth_method="none",
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
        )

    assert auth._cimd_manager is not None
    monkeypatch.setattr(auth._cimd_manager._fetcher, "fetch", _fetch)

    client = await auth.get_client(client_id)

    assert client is not None
    assert client.scope == "openid profile email offline_access"


@pytest.mark.anyio
async def test_create_mcp_auth_register_client_stores_required_scopes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = _build_test_auth(monkeypatch)
    captured: dict[str, object] = {}
    client_info = OAuthClientInformationFull(
        client_id="partial-scope-client",
        redirect_uris=[AnyUrl("http://localhost:3333/callback")],
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        token_endpoint_auth_method="none",
        scope="openid",
    )

    async def _register_client(
        self, incoming_client_info: OAuthClientInformationFull
    ) -> None:
        captured["scope"] = incoming_client_info.scope

    monkeypatch.setattr(mcp_auth.OIDCProxy, "register_client", _register_client)

    await auth.register_client(client_info)

    assert captured["scope"] == "openid profile email"


@pytest.mark.anyio
async def test_create_mcp_auth_get_client_keeps_cimd_path_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = _build_test_auth(monkeypatch)
    client_id = "https://client.example.com/.well-known/oauth-client.json"
    cimd_client = ProxyDCRClient(
        client_id=client_id,
        client_secret=None,
        redirect_uris=None,
        grant_types=["authorization_code", "refresh_token"],
        scope="openid profile email offline_access",
        token_endpoint_auth_method="none",
        cimd_document=CIMDDocument(
            client_id=AnyHttpUrl(client_id),
            redirect_uris=["http://localhost/callback"],
        ),
    )

    async def _get_client(self, incoming_client_id: str) -> ProxyDCRClient:
        assert incoming_client_id == client_id
        return cimd_client

    monkeypatch.setattr(mcp_auth.OIDCProxy, "get_client", _get_client)

    client = await auth.get_client(client_id)

    assert client is not None
    with pytest.raises(
        mcp_auth.InvalidRedirectUriError,
        match="does not match CIMD redirect_uris",
    ):
        client.validate_redirect_uri(AnyUrl("http://localhost:52175/other"))


@pytest.mark.anyio
async def test_extract_upstream_claims_falls_back_to_userinfo_email(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = _build_test_auth(monkeypatch)

    class _Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, str]:
            return {"sub": "user-123", "email": " user@example.com "}

    class _AsyncClient:
        async def __aenter__(self) -> _AsyncClient:
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        async def get(self, url: str, headers: dict[str, str]) -> _Response:
            assert url == "https://issuer.example.com/oauth2/userinfo"
            assert headers == {"Authorization": "Bearer upstream-access-token"}
            return _Response()

    monkeypatch.setattr(mcp_auth.httpx, "AsyncClient", _AsyncClient)

    claims = await auth._extract_upstream_claims(
        {
            "id_token": "header.eyJzdWIiOiAidXNlci0xMjMifQ.signature",
            "access_token": "upstream-access-token",
        }
    )

    assert claims == {"email": "user@example.com"}


@pytest.mark.anyio
async def test_extract_upstream_claims_rejects_mismatched_userinfo_subject(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = _build_test_auth(monkeypatch)

    class _Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, str]:
            return {"sub": "different-user", "email": " user@example.com "}

    class _AsyncClient:
        async def __aenter__(self) -> _AsyncClient:
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        async def get(self, url: str, headers: dict[str, str]) -> _Response:
            assert url == "https://issuer.example.com/oauth2/userinfo"
            assert headers == {"Authorization": "Bearer upstream-access-token"}
            return _Response()

    monkeypatch.setattr(mcp_auth.httpx, "AsyncClient", _AsyncClient)

    with pytest.raises(mcp_auth.TokenError) as exc_info:
        await auth._extract_upstream_claims(
            {
                "id_token": "header.eyJzdWIiOiAidXNlci0xMjMifQ.signature",
                "access_token": "upstream-access-token",
            }
        )

    assert exc_info.value.error == "invalid_client"
    assert exc_info.value.error_description is not None
    assert (
        "No email claim in internal issuer tokens" in exc_info.value.error_description
    )


@pytest.mark.anyio
async def test_extract_upstream_claims_maps_userinfo_failure_to_invalid_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = _build_test_auth(monkeypatch)

    class _AsyncClient:
        async def __aenter__(self) -> _AsyncClient:
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        async def get(self, url: str, headers: dict[str, str]) -> None:
            assert url == "https://issuer.example.com/oauth2/userinfo"
            assert headers == {"Authorization": "Bearer upstream-access-token"}
            raise RuntimeError("userinfo timeout")

    monkeypatch.setattr(mcp_auth.httpx, "AsyncClient", _AsyncClient)

    with pytest.raises(mcp_auth.TokenError) as exc_info:
        await auth._extract_upstream_claims(
            {
                "id_token": "header.eyJzdWIiOiAidXNlci0xMjMifQ.signature",
                "access_token": "upstream-access-token",
            }
        )

    assert exc_info.value.error == "invalid_grant"
    assert (
        exc_info.value.error_description
        == "Failed to resolve OIDC email claims from internal issuer"
    )


@pytest.mark.anyio
async def test_extract_upstream_claims_allows_missing_id_token_with_userinfo_email(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = _build_test_auth(monkeypatch)

    class _Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, str]:
            return {"email": " refresh@example.com "}

    class _AsyncClient:
        async def __aenter__(self) -> _AsyncClient:
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        async def get(self, url: str, headers: dict[str, str]) -> _Response:
            assert url == "https://issuer.example.com/oauth2/userinfo"
            assert headers == {"Authorization": "Bearer refreshed-access-token"}
            return _Response()

    monkeypatch.setattr(mcp_auth.httpx, "AsyncClient", _AsyncClient)

    claims = await auth._extract_upstream_claims(
        {
            "access_token": "refreshed-access-token",
        }
    )

    assert claims == {"email": "refresh@example.com"}


@pytest.mark.anyio
async def test_load_access_token_preserves_fastmcp_upstream_claims(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = _build_test_auth(monkeypatch)
    org_id = uuid.uuid4()
    ws_id = uuid.uuid4()
    user_id = uuid.uuid4()
    validated = AccessToken(
        token="upstream-access-token",
        client_id="",
        scopes=["openid", "profile", "email"],
        claims={"sub": str(user_id)},
    )

    async def _load_access_token(self, token: str) -> AccessToken:
        assert token == "fastmcp-jwt"
        return validated

    monkeypatch.setattr(mcp_auth.OIDCProxy, "load_access_token", _load_access_token)
    # jwt_issuer is a property backed by _jwt_issuer; use monkeypatch to set it.
    monkeypatch.setattr(
        auth,
        "_jwt_issuer",
        SimpleNamespace(
            verify_token=lambda token: {
                "client_id": "tracecat-client",
                "scope": f"organization:{org_id} workspace:{ws_id}",
                "upstream_claims": {"email": " user@example.com "},
            }
        ),
    )

    merged = cast(AccessToken, await auth.load_access_token("fastmcp-jwt"))
    assert merged.client_id == "tracecat-client"
    assert merged.scopes == [f"organization:{org_id}", f"workspace:{ws_id}"]
    assert merged.claims["email"] == "user@example.com"
    assert merged.claims["upstream_claims"] == {"email": " user@example.com "}
    monkeypatch.setattr(mcp_auth, "get_access_token", lambda: merged)
    assert mcp_auth.get_token_identity().user_id == user_id


@pytest.mark.anyio
async def test_mcp_pat_token_verifier_returns_fastmcp_access_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = uuid.uuid4()
    organization_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    raw_token = f"{MCP_PAT_PREFIX}raw-secret"

    async def _verify_mcp_personal_access_token(token: str) -> MCPPATIdentity | None:
        assert token == raw_token
        return MCPPATIdentity(
            key_id="pat_key_123",
            user_id=user_id,
            email="user@example.com",
            organization_id=organization_id,
            workspace_id=workspace_id,
            expires_at=None,
        )

    monkeypatch.setattr(
        mcp_auth,
        "verify_mcp_personal_access_token",
        _verify_mcp_personal_access_token,
    )

    access_token = await mcp_auth.MCPPATTokenVerifier().verify_token(raw_token)

    assert access_token is not None
    assert access_token.token == raw_token
    assert access_token.client_id == "mcp_pat:pat_key_123"
    assert access_token.claims == {
        "sub": str(user_id),
        "email": "user@example.com",
        "organization_id": str(organization_id),
        "organization_ids": [str(organization_id)],
        "client_id": "mcp_pat:pat_key_123",
        "workspace_id": str(workspace_id),
        "workspace_ids": [str(workspace_id)],
    }


@pytest.mark.anyio
async def test_mcp_pat_token_verifier_ignores_other_bearer_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _verify_mcp_personal_access_token(_token: str) -> MCPPATIdentity | None:
        raise AssertionError("non-MCP PAT tokens should not hit the PAT verifier")

    monkeypatch.setattr(
        mcp_auth,
        "verify_mcp_personal_access_token",
        _verify_mcp_personal_access_token,
    )

    assert await mcp_auth.MCPPATTokenVerifier().verify_token("oauth-token") is None


@pytest.mark.anyio
async def test_mcp_pat_bearer_header_reaches_auth_middleware(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    organization_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    raw_token = f"{MCP_PAT_PREFIX}raw-secret"

    async def _verify_mcp_personal_access_token(token: str) -> MCPPATIdentity | None:
        assert token == raw_token
        return MCPPATIdentity(
            key_id="pat_key_123",
            user_id=uuid.uuid4(),
            email="user@example.com",
            organization_id=organization_id,
            workspace_id=workspace_id,
            expires_at=None,
        )

    async def _protected_app(scope: Scope, receive: Receive, send: Send) -> None:
        access_token = scope["user"].access_token
        response = JSONResponse(
            {
                "client_id": access_token.client_id,
                "workspace_id": access_token.claims["workspace_id"],
            }
        )
        await response(scope, receive, send)

    monkeypatch.setattr(
        mcp_auth,
        "verify_mcp_personal_access_token",
        _verify_mcp_personal_access_token,
    )
    auth = mcp_auth.MCPPATTokenVerifier()
    app = Starlette(
        routes=[
            Route(
                "/mcp",
                endpoint=RequireAuthMiddleware(_protected_app, auth.required_scopes),
                methods=["POST"],
            )
        ],
        middleware=auth.get_middleware(),
    )

    response = TestClient(app).post(
        "/mcp",
        headers={"Authorization": f"Bearer {raw_token}"},
    )

    assert response.status_code == 200
    assert response.json() == {
        "client_id": "mcp_pat:pat_key_123",
        "workspace_id": str(workspace_id),
    }


def test_get_token_identity_extracts_ids_from_claims_and_scopes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org_id = uuid.uuid4()
    ws_id = uuid.uuid4()
    extra_org_id = uuid.uuid4()
    extra_ws_id = uuid.uuid4()

    token = type(
        "T",
        (),
        {
            "client_id": "tracecat-client",
            "scopes": [f"organization:{extra_org_id}", f"workspace:{extra_ws_id}"],
            "claims": {
                "sub": "tracecat-client",
                "organization_id": str(org_id),
                "workspace_id": str(ws_id),
            },
        },
    )()
    monkeypatch.setattr(mcp_auth, "get_access_token", lambda: token)

    identity = mcp_auth.get_token_identity()

    assert identity.client_id == "tracecat-client"
    assert identity.email is None
    assert identity.user_id is None
    assert identity.organization_ids == frozenset({org_id, extra_org_id})
    assert identity.workspace_ids == frozenset({ws_id, extra_ws_id})


def test_get_token_identity_reads_user_id_from_subject(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = uuid.uuid4()
    token = type(
        "T",
        (),
        {
            "client_id": "tracecat-client",
            "scopes": [],
            "claims": {"sub": str(user_id)},
        },
    )()
    monkeypatch.setattr(mcp_auth, "get_access_token", lambda: token)

    assert mcp_auth.get_token_identity().user_id == user_id

    token.claims["sub"] = "not-a-uuid"
    assert mcp_auth.get_token_identity().user_id is None


def test_get_token_identity_reads_email_from_upstream_claims(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = type(
        "T",
        (),
        {
            "client_id": "tracecat-client",
            "scopes": [],
            "claims": {
                "client_id": "tracecat-client",
                "upstream_claims": {"email": " user@example.com "},
            },
        },
    )()
    monkeypatch.setattr(mcp_auth, "get_access_token", lambda: token)

    identity = mcp_auth.get_token_identity()

    assert identity.client_id == "tracecat-client"
    assert identity.email == "user@example.com"


@pytest.mark.parametrize(
    ("token_client_id", "expected_client_id"),
    [
        pytest.param("oauth-client-id", "oauth-client-id", id="prefers-client-id"),
        pytest.param("", "user-subject-id", id="empty-falls-back-to-sub"),
        pytest.param(None, "user-subject-id", id="null-falls-back-to-sub"),
    ],
)
def test_get_token_identity_client_id_resolution(
    monkeypatch: pytest.MonkeyPatch,
    token_client_id: str | None,
    expected_client_id: str,
) -> None:
    token = type(
        "T",
        (),
        {
            "client_id": token_client_id,
            "scopes": [],
            "claims": {
                "sub": "user-subject-id",
            },
        },
    )()
    monkeypatch.setattr(mcp_auth, "get_access_token", lambda: token)

    identity = mcp_auth.get_token_identity()

    assert identity.client_id == expected_client_id


def test_get_token_identity_requires_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp_auth, "get_access_token", lambda: None)

    with pytest.raises(ValueError, match="Authentication required"):
        mcp_auth.get_token_identity()


@pytest.mark.anyio
async def test_list_workspaces_for_request_passes_claimed_org_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = uuid.uuid4()
    org_id_1 = uuid.uuid4()
    org_id_2 = uuid.uuid4()
    captured: dict[str, object] = {}

    identity = mcp_auth.MCPTokenIdentity(
        client_id="tracecat-client",
        email="user@example.com",
        user_id=user_id,
        organization_ids=frozenset({org_id_1, org_id_2}),
    )

    async def _list_user_workspaces(
        user_id_arg: uuid.UUID,
        organization_ids: frozenset[uuid.UUID] | None = None,
    ) -> list[dict[str, str]]:
        captured["user_id"] = user_id_arg
        captured["organization_ids"] = organization_ids
        return []

    monkeypatch.setattr(mcp_auth, "get_token_identity", lambda: identity)
    monkeypatch.setattr(mcp_auth, "list_user_workspaces", _list_user_workspaces)

    await mcp_auth.list_workspaces_for_request()

    assert captured["user_id"] == user_id
    assert captured["organization_ids"] == frozenset({org_id_1, org_id_2})


@pytest.mark.anyio
async def test_list_workspaces_for_request_uses_subject_from_upstream_claims(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = uuid.uuid4()
    captured: dict[str, object] = {}
    token = type(
        "T",
        (),
        {
            "client_id": "tracecat-client",
            "scopes": [],
            "claims": {
                "sub": str(user_id),
                "client_id": "tracecat-client",
                "upstream_claims": {"email": " user@example.com "},
            },
        },
    )()

    async def _list_user_workspaces(
        user_id_arg: uuid.UUID,
        organization_ids: frozenset[uuid.UUID] | None = None,
    ) -> list[dict[str, str]]:
        captured["user_id"] = user_id_arg
        captured["organization_ids"] = organization_ids
        return []

    monkeypatch.setattr(mcp_auth, "get_access_token", lambda: token)
    monkeypatch.setattr(mcp_auth, "list_user_workspaces", _list_user_workspaces)

    await mcp_auth.list_workspaces_for_request()

    assert captured["user_id"] == user_id
    assert captured["organization_ids"] is None


@pytest.mark.anyio
async def test_list_workspaces_for_request_filters_claimed_workspace_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    other_workspace_id = uuid.uuid4()
    org_id = uuid.uuid4()
    other_org_id = uuid.uuid4()
    identity = mcp_auth.MCPTokenIdentity(
        client_id="mcp_pat:pat_key_123",
        email="user@example.com",
        user_id=user_id,
        workspace_ids=frozenset({workspace_id}),
    )

    async def _list_user_workspaces(
        _user_id: uuid.UUID,
        organization_ids: frozenset[uuid.UUID] | None = None,
    ) -> list[dict[str, str]]:
        assert organization_ids is None
        return [
            {
                "id": str(workspace_id),
                "name": "Allowed",
                "org_id": str(org_id),
                "org_slug": "org-a",
            },
            {
                "id": str(other_workspace_id),
                "name": "Other",
                "org_id": str(other_org_id),
                "org_slug": "org-b",
            },
        ]

    monkeypatch.setattr(mcp_auth, "get_token_identity", lambda: identity)
    monkeypatch.setattr(mcp_auth, "list_user_workspaces", _list_user_workspaces)

    assert await mcp_auth.list_workspaces_for_request() == [
        {
            "id": str(workspace_id),
            "name": "Allowed",
            "org_id": str(org_id),
            "org_slug": "org-a",
        }
    ]


@pytest.mark.anyio
async def test_resolve_role_for_request_rejects_unscoped_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    requested_workspace_id = uuid.uuid4()
    identity = mcp_auth.MCPTokenIdentity(
        client_id="mcp_pat:pat_key_123",
        email="user@example.com",
        user_id=user_id,
        workspace_ids=frozenset({workspace_id}),
    )

    async def _resolve_role(_user_id: uuid.UUID, _workspace_id: uuid.UUID) -> Role:
        raise AssertionError("workspace scope should be checked before role resolution")

    monkeypatch.setattr(mcp_auth, "get_token_identity", lambda: identity)
    monkeypatch.setattr(mcp_auth, "resolve_role", _resolve_role)

    with pytest.raises(ValueError, match="not scoped to the requested workspace"):
        await mcp_auth.resolve_role_for_request(requested_workspace_id)


@pytest.mark.anyio
async def test_resolve_role_for_request_allows_claimed_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    organization_id = uuid.uuid4()
    user_id = uuid.uuid4()
    identity = mcp_auth.MCPTokenIdentity(
        client_id="mcp_pat:pat_key_123",
        email="user@example.com",
        user_id=user_id,
        workspace_ids=frozenset({workspace_id}),
    )
    expected_role = Role(
        type="user",
        user_id=user_id,
        workspace_id=workspace_id,
        organization_id=organization_id,
        service_id="tracecat-mcp",
    )

    async def _resolve_role(
        user_id_arg: uuid.UUID, workspace_id_arg: uuid.UUID
    ) -> Role:
        assert user_id_arg == user_id
        assert workspace_id_arg == workspace_id
        return expected_role

    monkeypatch.setattr(mcp_auth, "get_token_identity", lambda: identity)
    monkeypatch.setattr(mcp_auth, "resolve_role", _resolve_role)

    assert await mcp_auth.resolve_role_for_request(workspace_id) == expected_role


@pytest.mark.anyio
async def test_resolve_role_for_request_respects_claimed_org_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    scoped_org_id = uuid.uuid4()
    other_org_id = uuid.uuid4()
    identity = mcp_auth.MCPTokenIdentity(
        client_id="mcp_pat:pat_key_123",
        email="user@example.com",
        user_id=uuid.uuid4(),
        organization_ids=frozenset({scoped_org_id}),
    )

    async def _resolve_workspace_org(_workspace_id: uuid.UUID) -> uuid.UUID:
        assert _workspace_id == workspace_id
        return other_org_id

    async def _resolve_role(_user_id: uuid.UUID, _workspace_id: uuid.UUID) -> Role:
        raise AssertionError("org scope should be checked before role resolution")

    monkeypatch.setattr(mcp_auth, "get_token_identity", lambda: identity)
    monkeypatch.setattr(mcp_auth, "resolve_workspace_org", _resolve_workspace_org)
    monkeypatch.setattr(mcp_auth, "resolve_role", _resolve_role)

    with pytest.raises(ValueError, match="not scoped to the requested organization"):
        await mcp_auth.resolve_role_for_request(workspace_id)


@pytest.mark.anyio
async def test_resolve_role_for_request_allows_claimed_org_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    organization_id = uuid.uuid4()
    user_id = uuid.uuid4()
    identity = mcp_auth.MCPTokenIdentity(
        client_id="mcp_pat:pat_key_123",
        email="user@example.com",
        user_id=user_id,
        organization_ids=frozenset({organization_id}),
    )
    expected_role = Role(
        type="user",
        user_id=user_id,
        workspace_id=workspace_id,
        organization_id=organization_id,
        service_id="tracecat-mcp",
    )

    async def _resolve_workspace_org(_workspace_id: uuid.UUID) -> uuid.UUID:
        assert _workspace_id == workspace_id
        return organization_id

    async def _resolve_role(
        user_id_arg: uuid.UUID, workspace_id_arg: uuid.UUID
    ) -> Role:
        assert user_id_arg == user_id
        assert workspace_id_arg == workspace_id
        return expected_role

    monkeypatch.setattr(mcp_auth, "get_token_identity", lambda: identity)
    monkeypatch.setattr(mcp_auth, "resolve_workspace_org", _resolve_workspace_org)
    monkeypatch.setattr(mcp_auth, "resolve_role", _resolve_role)

    assert await mcp_auth.resolve_role_for_request(workspace_id) == expected_role


@pytest.mark.anyio
async def test_resolve_role_for_request_uses_user_subject(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    organization_id = uuid.uuid4()
    identity = mcp_auth.MCPTokenIdentity(
        client_id="tracecat-client",
        email="person@example.com",
        user_id=user_id,
    )
    lookup_calls: list[uuid.UUID] = []

    async def _resolve_user_by_id(user_id_arg: uuid.UUID) -> SimpleNamespace:
        lookup_calls.append(user_id_arg)
        return SimpleNamespace(id=user_id, is_superuser=False)

    async def _resolve_workspace_org(_workspace_id: uuid.UUID) -> uuid.UUID:
        return organization_id

    async def _compute_effective_scopes(_role) -> frozenset[str]:
        return frozenset()

    async def _resolve_workspace_membership(
        _user_id: uuid.UUID, _workspace_id: uuid.UUID
    ) -> None:
        return None

    async def _enforce_allowlist(_user: object, _role: Role) -> None:
        return None

    monkeypatch.setattr(mcp_auth, "get_token_identity", lambda: identity)
    monkeypatch.setattr(mcp_auth, "resolve_user_by_id", _resolve_user_by_id)
    monkeypatch.setattr(mcp_auth, "resolve_workspace_org", _resolve_workspace_org)
    monkeypatch.setattr(mcp_auth, "compute_effective_scopes", _compute_effective_scopes)
    monkeypatch.setattr(
        mcp_auth, "resolve_workspace_membership", _resolve_workspace_membership
    )
    monkeypatch.setattr(mcp_auth, "_enforce_mcp_org_ip_allowlist", _enforce_allowlist)

    role = await mcp_auth.resolve_role_for_request(workspace_id)

    assert lookup_calls == [user_id]
    assert role.user_id == user_id
    assert not hasattr(mcp_auth, "resolve_user_by_email")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "resolver_name",
    [
        "resolve_role_for_request",
        "resolve_org_role_for_request",
        "list_workspaces_for_request",
    ],
)
async def test_mcp_request_helpers_require_user_subject(
    monkeypatch: pytest.MonkeyPatch,
    resolver_name: str,
) -> None:
    identity = mcp_auth.MCPTokenIdentity(
        client_id="tracecat-client",
        email="person@example.com",
    )
    monkeypatch.setattr(mcp_auth, "get_token_identity", lambda: identity)

    with pytest.raises(ValueError, match="^Token does not contain a user subject$"):
        if resolver_name == "resolve_role_for_request":
            await mcp_auth.resolve_role_for_request(uuid.uuid4())
        elif resolver_name == "resolve_org_role_for_request":
            await mcp_auth.resolve_org_role_for_request()
        else:
            await mcp_auth.list_workspaces_for_request()


@pytest.mark.anyio
async def test_resolve_role_superuser_uses_rbac_for_workspace_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    organization_id = uuid.uuid4()

    async def _resolve_user_by_id(_user_id: uuid.UUID) -> SimpleNamespace:
        return SimpleNamespace(id=user_id, is_superuser=True)

    async def _resolve_workspace_org(_workspace_id: uuid.UUID) -> uuid.UUID:
        assert _workspace_id == workspace_id
        return organization_id

    async def _compute_effective_scopes(_role) -> frozenset[str]:
        assert _role.is_platform_superuser is False
        return frozenset({"org:workspace:read"})

    async def _resolve_workspace_membership(
        _user_id: uuid.UUID, _workspace_id: uuid.UUID
    ) -> None:
        raise AssertionError("superusers should not require workspace membership")

    monkeypatch.setattr(mcp_auth, "resolve_user_by_id", _resolve_user_by_id)
    monkeypatch.setattr(mcp_auth, "resolve_workspace_org", _resolve_workspace_org)
    monkeypatch.setattr(mcp_auth, "compute_effective_scopes", _compute_effective_scopes)
    monkeypatch.setattr(
        mcp_auth,
        "resolve_workspace_membership",
        _resolve_workspace_membership,
    )
    monkeypatch.setattr(mcp_auth.config, "TRACECAT__EE_MULTI_TENANT", False)

    role = await mcp_auth.resolve_role(user_id, workspace_id)

    assert role.user_id == user_id
    assert role.workspace_id == workspace_id
    assert role.organization_id == organization_id
    assert role.is_platform_superuser is False
    assert role.scopes == frozenset({"org:workspace:read"})


@pytest.mark.anyio
async def test_resolve_role_requires_superuser_workspace_membership_without_org_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    organization_id = uuid.uuid4()

    async def _resolve_user_by_id(_user_id: uuid.UUID) -> SimpleNamespace:
        return SimpleNamespace(id=user_id, is_superuser=True)

    async def _resolve_workspace_org(_workspace_id: uuid.UUID) -> uuid.UUID:
        assert _workspace_id == workspace_id
        return organization_id

    async def _compute_effective_scopes(_role) -> frozenset[str]:
        assert _role.is_platform_superuser is False
        return frozenset()

    async def _resolve_workspace_membership(
        _user_id: uuid.UUID, _workspace_id: uuid.UUID
    ) -> None:
        raise ValueError("no access")

    monkeypatch.setattr(mcp_auth, "resolve_user_by_id", _resolve_user_by_id)
    monkeypatch.setattr(mcp_auth, "resolve_workspace_org", _resolve_workspace_org)
    monkeypatch.setattr(mcp_auth, "compute_effective_scopes", _compute_effective_scopes)
    monkeypatch.setattr(
        mcp_auth,
        "resolve_workspace_membership",
        _resolve_workspace_membership,
    )
    monkeypatch.setattr(mcp_auth.config, "TRACECAT__EE_MULTI_TENANT", True)

    with pytest.raises(ValueError, match="no access"):
        await mcp_auth.resolve_role(user_id, workspace_id)


@pytest.mark.anyio
async def test_resolve_role_allows_direct_workspace_membership_without_org_membership(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    organization_id = uuid.uuid4()
    captured: dict[str, object] = {}

    async def _resolve_user_by_id(_user_id: uuid.UUID) -> SimpleNamespace:
        return SimpleNamespace(id=user_id, is_superuser=False)

    async def _resolve_workspace_org(_workspace_id: uuid.UUID) -> uuid.UUID:
        return organization_id

    async def _compute_effective_scopes(_role) -> frozenset[str]:
        return frozenset()

    async def _resolve_workspace_membership(
        user_id_arg: uuid.UUID, workspace_id_arg: uuid.UUID
    ) -> None:
        captured["user_id"] = user_id_arg
        captured["workspace_id"] = workspace_id_arg

    monkeypatch.setattr(mcp_auth, "resolve_user_by_id", _resolve_user_by_id)
    monkeypatch.setattr(mcp_auth, "resolve_workspace_org", _resolve_workspace_org)
    monkeypatch.setattr(mcp_auth, "compute_effective_scopes", _compute_effective_scopes)
    monkeypatch.setattr(
        mcp_auth,
        "resolve_workspace_membership",
        _resolve_workspace_membership,
    )

    role = await mcp_auth.resolve_role(user_id, workspace_id)

    assert captured == {"user_id": user_id, "workspace_id": workspace_id}
    assert role.organization_id == organization_id
    assert role.workspace_id == workspace_id
    assert role.scopes == frozenset()


@pytest.mark.anyio
async def test_list_user_workspaces_includes_direct_memberships_without_org_membership(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    org_id = uuid.uuid4()

    class _ScalarResult:
        def __init__(self, values: list[uuid.UUID]) -> None:
            self._values = values

        def all(self) -> list[uuid.UUID]:
            return self._values

    class _TupleResult:
        def __init__(self, values: list[tuple[uuid.UUID, str, uuid.UUID, str]]) -> None:
            self._values = values

        def all(self) -> list[tuple[uuid.UUID, str, uuid.UUID, str]]:
            return self._values

    class _Result:
        def __init__(
            self,
            *,
            scalars: list[uuid.UUID] | None = None,
            tuples: list[tuple[uuid.UUID, str, uuid.UUID, str]] | None = None,
        ) -> None:
            self._scalars = scalars or []
            self._tuples = tuples or []

        def scalars(self) -> _ScalarResult:
            return _ScalarResult(self._scalars)

        def tuples(self) -> _TupleResult:
            return _TupleResult(self._tuples)

    class _Session:
        def __init__(self) -> None:
            self._calls = 0

        async def execute(self, _stmt):
            self._calls += 1
            if self._calls == 1:
                return _Result(scalars=[])
            if self._calls == 2:
                return _Result(tuples=[(workspace_id, "Workspace A", org_id, "org-a")])
            raise AssertionError("unexpected extra query")

    class _AsyncContext:
        def __init__(self, session: _Session) -> None:
            self._session = session

        async def __aenter__(self) -> _Session:
            return self._session

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

    async def _resolve_user_by_id(_user_id: uuid.UUID) -> SimpleNamespace:
        return SimpleNamespace(id=user_id, is_superuser=False)

    monkeypatch.setattr(mcp_auth, "resolve_user_by_id", _resolve_user_by_id)
    monkeypatch.setattr(
        mcp_auth,
        "get_async_session_bypass_rls_context_manager",
        lambda: _AsyncContext(_Session()),
    )

    workspaces = await mcp_auth.list_user_workspaces(user_id)

    assert workspaces == [
        {
            "id": str(workspace_id),
            "name": "Workspace A",
            "org_id": str(org_id),
            "org_slug": "org-a",
        }
    ]


@pytest.mark.anyio
async def test_list_user_workspaces_for_superuser_uses_membership_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    org_id = uuid.uuid4()

    class _ScalarResult:
        def __init__(self, values: list[uuid.UUID]) -> None:
            self._values = values

        def all(self) -> list[uuid.UUID]:
            return self._values

    class _TupleResult:
        def __init__(self, values: list[tuple[uuid.UUID, str, uuid.UUID, str]]) -> None:
            self._values = values

        def all(self) -> list[tuple[uuid.UUID, str, uuid.UUID, str]]:
            return self._values

    class _Result:
        def __init__(
            self,
            *,
            scalars: list[uuid.UUID] | None = None,
            tuples: list[tuple[uuid.UUID, str, uuid.UUID, str]] | None = None,
        ) -> None:
            self._scalars = scalars or []
            self._tuples = tuples or []

        def scalars(self) -> _ScalarResult:
            return _ScalarResult(self._scalars)

        def tuples(self) -> _TupleResult:
            return _TupleResult(self._tuples)

    class _Session:
        def __init__(self) -> None:
            self._calls = 0

        async def execute(self, _stmt):
            self._calls += 1
            if self._calls == 1:
                return _Result(scalars=[])
            if self._calls == 2:
                return _Result(tuples=[(workspace_id, "Workspace A", org_id, "org-a")])
            raise AssertionError("unexpected extra query")

    class _AsyncContext:
        def __init__(self, session: _Session) -> None:
            self._session = session

        async def __aenter__(self) -> _Session:
            return self._session

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

    async def _resolve_user_by_id(_user_id: uuid.UUID) -> SimpleNamespace:
        return SimpleNamespace(id=user_id, is_superuser=True)

    monkeypatch.setattr(mcp_auth, "resolve_user_by_id", _resolve_user_by_id)
    monkeypatch.setattr(
        mcp_auth,
        "get_async_session_bypass_rls_context_manager",
        lambda: _AsyncContext(_Session()),
    )
    monkeypatch.setattr(mcp_auth.config, "TRACECAT__EE_MULTI_TENANT", True)

    workspaces = await mcp_auth.list_user_workspaces(user_id)

    assert workspaces == [
        {
            "id": str(workspace_id),
            "name": "Workspace A",
            "org_id": str(org_id),
            "org_slug": "org-a",
        }
    ]


@pytest.mark.anyio
async def test_mcp_pre_role_lookups_use_dedicated_session_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class SessionManagerUsed(Exception):
        pass

    class _AsyncContext:
        async def __aenter__(self) -> None:
            raise SessionManagerUsed

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

    async def _resolve_user_by_id(_user_id: uuid.UUID) -> SimpleNamespace:
        return SimpleNamespace(id=uuid.uuid4(), is_superuser=False)

    cases: list[tuple[str, AsyncLookup, tuple[object, ...], bool]] = [
        (
            "resolve_user_by_id",
            mcp_auth.resolve_user_by_id,
            (uuid.uuid4(),),
            False,
        ),
        (
            "resolve_org_membership",
            mcp_auth.resolve_org_membership,
            (uuid.uuid4(), uuid.uuid4()),
            False,
        ),
        (
            "resolve_workspace_org",
            mcp_auth.resolve_workspace_org,
            (uuid.uuid4(),),
            False,
        ),
        (
            "resolve_workspace_membership",
            mcp_auth.resolve_workspace_membership,
            (uuid.uuid4(), uuid.uuid4()),
            False,
        ),
        (
            "list_user_workspaces",
            mcp_auth.list_user_workspaces,
            (uuid.uuid4(),),
            True,
        ),
    ]

    for _, fn, args, stub_user_lookup in cases:
        call_count = 0

        def _session_manager_factory() -> _AsyncContext:
            nonlocal call_count
            call_count += 1
            return _AsyncContext()

        with monkeypatch.context() as patch_ctx:
            patch_ctx.setattr(
                mcp_auth,
                "get_async_session_bypass_rls_context_manager",
                _session_manager_factory,
            )
            if stub_user_lookup:
                patch_ctx.setattr(
                    mcp_auth,
                    "resolve_user_by_id",
                    _resolve_user_by_id,
                )

            with pytest.raises(SessionManagerUsed):
                await fn(*args)

        assert call_count == 1


@pytest.mark.anyio
async def test_resolve_user_by_id_reports_missing_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = uuid.uuid4()

    class _Result:
        def scalars(self) -> _Result:
            return self

        def first(self) -> None:
            return None

    class _Session:
        async def execute(self, _stmt) -> _Result:
            return _Result()

    class _AsyncContext:
        async def __aenter__(self) -> _Session:
            return _Session()

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

    monkeypatch.setattr(
        mcp_auth,
        "get_async_session_bypass_rls_context_manager",
        lambda: _AsyncContext(),
    )

    with pytest.raises(ValueError) as exc_info:
        await mcp_auth.resolve_user_by_id(user_id)

    assert str(exc_info.value) == f"No user found for id: {user_id}"


def _patch_resolve_org_role_deps(
    monkeypatch: pytest.MonkeyPatch,
    *,
    identity_org_ids: frozenset[uuid.UUID] = frozenset(),
    identity_workspace_ids: frozenset[uuid.UUID] = frozenset(),
    membership_org_ids: list[uuid.UUID],
    user_id: uuid.UUID | None = None,
    is_superuser: bool = False,
) -> None:
    """Wire token identity, user lookup, and the membership query."""

    user_id = user_id or uuid.uuid4()

    class _Result:
        def __init__(self, values: list[uuid.UUID]) -> None:
            self._values = values

        def all(self) -> list[tuple[uuid.UUID]]:
            return [(v,) for v in self._values]

    class _Session:
        async def execute(self, _stmt):
            return _Result(membership_org_ids)

    class _AsyncContext:
        def __init__(self, session: _Session) -> None:
            self._session = session

        async def __aenter__(self) -> _Session:
            return self._session

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

    identity = SimpleNamespace(
        client_id="tracecat-client",
        email="user@example.com",
        user_id=user_id,
        organization_ids=identity_org_ids,
        workspace_ids=identity_workspace_ids,
    )

    async def _resolve_user_by_id(_user_id: uuid.UUID) -> SimpleNamespace:
        return SimpleNamespace(id=user_id, is_superuser=is_superuser)

    async def _compute_effective_scopes(_role) -> frozenset[str]:
        return frozenset({"org:registry:update"})

    monkeypatch.setattr(mcp_auth, "get_token_identity", lambda: identity)
    monkeypatch.setattr(mcp_auth, "resolve_user_by_id", _resolve_user_by_id)
    monkeypatch.setattr(mcp_auth, "compute_effective_scopes", _compute_effective_scopes)
    monkeypatch.setattr(
        mcp_auth,
        "get_async_session_bypass_rls_context_manager",
        lambda: _AsyncContext(_Session()),
    )
    monkeypatch.setattr(mcp_auth.config, "TRACECAT__EE_MULTI_TENANT", False)


@pytest.mark.anyio
async def test_resolve_org_role_intersects_token_scoping_with_memberships(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scoped token + multi-org user should resolve cleanly to the scoped org."""
    scoped_org = uuid.uuid4()
    other_org = uuid.uuid4()
    _patch_resolve_org_role_deps(
        monkeypatch,
        identity_org_ids=frozenset({scoped_org}),
        membership_org_ids=[scoped_org, other_org],
    )

    role = await mcp_auth.resolve_org_role_for_request()

    assert role.organization_id == scoped_org
    assert role.workspace_id is None


@pytest.mark.anyio
async def test_resolve_org_role_rejects_workspace_scoped_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    _patch_resolve_org_role_deps(
        monkeypatch,
        identity_org_ids=frozenset({uuid.uuid4()}),
        identity_workspace_ids=frozenset({workspace_id}),
        membership_org_ids=[uuid.uuid4()],
    )

    with pytest.raises(ValueError, match="organization-level tools"):
        await mcp_auth.resolve_org_role_for_request()


@pytest.mark.anyio
async def test_resolve_org_role_unscoped_token_with_single_membership(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unscoped token + single-org user resolves without scoping."""
    org = uuid.uuid4()
    _patch_resolve_org_role_deps(
        monkeypatch,
        identity_org_ids=frozenset(),
        membership_org_ids=[org],
    )

    role = await mcp_auth.resolve_org_role_for_request()

    assert role.organization_id == org


@pytest.mark.anyio
async def test_resolve_org_role_unscoped_token_with_multi_org_user_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unscoped token + multi-org user must surface a clear error."""
    _patch_resolve_org_role_deps(
        monkeypatch,
        identity_org_ids=frozenset(),
        membership_org_ids=[uuid.uuid4(), uuid.uuid4()],
    )

    with pytest.raises(ValueError, match="org_id"):
        await mcp_auth.resolve_org_role_for_request()


@pytest.mark.anyio
async def test_resolve_org_role_unscoped_token_accepts_explicit_org_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unscoped token + multi-org user resolves when the tool supplies org ID."""
    selected_org = uuid.uuid4()
    other_org = uuid.uuid4()
    _patch_resolve_org_role_deps(
        monkeypatch,
        identity_org_ids=frozenset(),
        membership_org_ids=[selected_org, other_org],
    )

    role = await mcp_auth.resolve_org_role_for_request(organization_id=selected_org)

    assert role.organization_id == selected_org


@pytest.mark.anyio
async def test_resolve_org_role_explicit_org_respects_token_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A token scoped to org A cannot request an org-scoped role for org B."""
    scoped_org = uuid.uuid4()
    other_org = uuid.uuid4()
    _patch_resolve_org_role_deps(
        monkeypatch,
        identity_org_ids=frozenset({scoped_org}),
        membership_org_ids=[scoped_org, other_org],
    )

    with pytest.raises(ValueError, match="not scoped to the requested organization"):
        await mcp_auth.resolve_org_role_for_request(organization_id=other_org)


@pytest.mark.anyio
async def test_resolve_org_role_token_scoped_to_unowned_org_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Token scoped to an org the user has no membership in must error."""
    user_id = uuid.uuid4()
    foreign_org = uuid.uuid4()
    _patch_resolve_org_role_deps(
        monkeypatch,
        identity_org_ids=frozenset({foreign_org}),
        membership_org_ids=[uuid.uuid4()],
        user_id=user_id,
    )

    with pytest.raises(ValueError, match="matching the token's org scope") as exc_info:
        await mcp_auth.resolve_org_role_for_request()

    assert f"User {user_id} has no organization memberships" in str(exc_info.value)


@pytest.mark.anyio
async def test_resolve_org_role_superuser_uses_membership_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Superuser accounts resolve org-scoped MCP roles from memberships."""
    org_id = uuid.uuid4()
    _patch_resolve_org_role_deps(
        monkeypatch,
        identity_org_ids=frozenset(),
        membership_org_ids=[org_id],
        is_superuser=True,
    )

    role = await mcp_auth.resolve_org_role_for_request()

    assert role.organization_id == org_id
    assert role.is_platform_superuser is False


def _capture_ip_allowlist_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> list[dict[str, object]]:
    events: list[dict[str, object]] = []

    async def _emit(**kwargs: object) -> None:
        events.append(kwargs)

    monkeypatch.setattr(
        ip_allowlist_enforcement, "emit_ip_allowlist_denial_audit", _emit
    )
    return events


def _patch_resolve_role_deps(
    monkeypatch: pytest.MonkeyPatch,
    *,
    organization_id: uuid.UUID,
    is_superuser: bool = False,
) -> uuid.UUID:
    user_id = uuid.uuid4()

    async def _resolve_user_by_id(_user_id: uuid.UUID) -> SimpleNamespace:
        return SimpleNamespace(id=user_id, is_superuser=is_superuser)

    async def _resolve_workspace_org(_workspace_id: uuid.UUID) -> uuid.UUID:
        return organization_id

    async def _compute_effective_scopes(_role) -> frozenset[str]:
        return frozenset({"org:workspace:read"})

    monkeypatch.setattr(mcp_auth, "resolve_user_by_id", _resolve_user_by_id)
    monkeypatch.setattr(mcp_auth, "resolve_workspace_org", _resolve_workspace_org)
    monkeypatch.setattr(mcp_auth, "compute_effective_scopes", _compute_effective_scopes)
    return user_id


@pytest.mark.anyio
async def test_resolve_role_denies_ip_outside_org_allowlist_and_audits(
    monkeypatch: pytest.MonkeyPatch,
    org_ip_allowlists: dict[str, OrgIPAllowlist],
) -> None:
    organization_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    user_id = _patch_resolve_role_deps(monkeypatch, organization_id=organization_id)
    org_ip_allowlists[str(organization_id)] = compile_allowlist(
        enabled=True, cidrs=["2001:db8::/32"]
    )
    events = _capture_ip_allowlist_audit(monkeypatch)
    client_ip("2001:db9::1")

    with pytest.raises(ValueError, match=IP_ALLOWLIST_DENIED_DETAIL):
        await mcp_auth.resolve_role(user_id, workspace_id)

    assert len(events) == 1
    event = events[0]
    assert event["organization_id"] == organization_id
    assert event["operation"] == "mcp_request"
    assert event["audit_sink"] == "organization"
    audit_role = event["role"]
    assert isinstance(audit_role, Role)
    assert audit_role.user_id == user_id
    assert audit_role.workspace_id == workspace_id
    assert audit_role.service_id == "tracecat-mcp"


@pytest.mark.anyio
async def test_resolve_role_allows_ip_inside_org_allowlist(
    monkeypatch: pytest.MonkeyPatch,
    org_ip_allowlists: dict[str, OrgIPAllowlist],
) -> None:
    organization_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    user_id = _patch_resolve_role_deps(monkeypatch, organization_id=organization_id)
    org_ip_allowlists[str(organization_id)] = compile_allowlist(
        enabled=True, cidrs=["2001:db8::/32"]
    )
    events = _capture_ip_allowlist_audit(monkeypatch)
    client_ip("2001:db8::42")

    role = await mcp_auth.resolve_role(user_id, workspace_id)

    assert role.organization_id == organization_id
    assert events == []


@pytest.mark.anyio
async def test_resolve_role_superuser_is_not_limited_by_org_allowlist(
    monkeypatch: pytest.MonkeyPatch,
    org_ip_allowlists: dict[str, OrgIPAllowlist],
) -> None:
    organization_id = uuid.uuid4()
    user_id = _patch_resolve_role_deps(
        monkeypatch, organization_id=organization_id, is_superuser=True
    )
    org_ip_allowlists[str(organization_id)] = compile_allowlist(
        enabled=True, cidrs=["203.0.113.0/24"]
    )
    events = _capture_ip_allowlist_audit(monkeypatch)
    client_ip("198.51.100.9")

    role = await mcp_auth.resolve_role(user_id, uuid.uuid4())

    assert role.organization_id == organization_id
    assert events == []


@pytest.mark.anyio
async def test_resolve_org_role_denies_ip_outside_org_allowlist_and_audits(
    monkeypatch: pytest.MonkeyPatch,
    org_ip_allowlists: dict[str, OrgIPAllowlist],
) -> None:
    org_id = uuid.uuid4()
    _patch_resolve_org_role_deps(
        monkeypatch,
        identity_org_ids=frozenset(),
        membership_org_ids=[org_id],
    )
    org_ip_allowlists[str(org_id)] = compile_allowlist(
        enabled=True, cidrs=["203.0.113.0/24"]
    )
    events = _capture_ip_allowlist_audit(monkeypatch)
    client_ip("198.51.100.9")

    with pytest.raises(ValueError, match=IP_ALLOWLIST_DENIED_DETAIL):
        await mcp_auth.resolve_org_role_for_request()

    assert [(e["organization_id"], e["operation"]) for e in events] == [
        (org_id, "mcp_request")
    ]


@pytest.mark.anyio
async def test_resolve_role_denial_emits_failure_audit_event(
    monkeypatch: pytest.MonkeyPatch,
    org_ip_allowlists: dict[str, OrgIPAllowlist],
) -> None:
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    organization_id = uuid.uuid4()
    user_id = _patch_resolve_role_deps(monkeypatch, organization_id=organization_id)
    org_ip_allowlists[str(organization_id)] = compile_allowlist(
        enabled=True, cidrs=["203.0.113.0/24"]
    )
    create_event = AsyncMock()
    captured_sinks: list[object] = []

    @asynccontextmanager
    async def _with_session(role=None, *, session=None, audit_sink=None):
        captured_sinks.append(audit_sink)
        yield SimpleNamespace(create_event=create_event)

    monkeypatch.setattr(
        ip_allowlist_enforcement.AuditService, "with_session", _with_session
    )
    client_ip("198.51.100.9")

    with pytest.raises(ValueError, match=IP_ALLOWLIST_DENIED_DETAIL):
        await mcp_auth.resolve_role(user_id, uuid.uuid4())

    assert captured_sinks == ["organization"]
    create_event.assert_awaited_once_with(
        resource_type="ip_allowlist",
        action="deny",
        resource_id=organization_id,
        status=AuditEventStatus.FAILURE,
        data={"operation": "mcp_request"},
    )


@pytest.mark.anyio
async def test_list_workspaces_for_request_hides_orgs_that_deny_client_ip(
    monkeypatch: pytest.MonkeyPatch,
    org_ip_allowlists: dict[str, OrgIPAllowlist],
) -> None:
    allowed_org = uuid.uuid4()
    denied_org = uuid.uuid4()
    user_id = uuid.uuid4()
    identity = mcp_auth.MCPTokenIdentity(
        client_id="tracecat-client", email="user@example.com", user_id=user_id
    )
    workspaces = [
        {
            "id": str(uuid.uuid4()),
            "name": "A",
            "org_id": str(allowed_org),
            "org_slug": "a",
        },
        {
            "id": str(uuid.uuid4()),
            "name": "B",
            "org_id": str(denied_org),
            "org_slug": "b",
        },
    ]
    is_superuser = False

    async def _list_user_workspaces(
        _user_id: uuid.UUID, organization_ids: frozenset[uuid.UUID] | None = None
    ) -> list[dict[str, str]]:
        return workspaces

    async def _resolve_user_by_id(_user_id: uuid.UUID) -> SimpleNamespace:
        return SimpleNamespace(id=user_id, is_superuser=is_superuser)

    monkeypatch.setattr(mcp_auth, "get_token_identity", lambda: identity)
    monkeypatch.setattr(mcp_auth, "list_user_workspaces", _list_user_workspaces)
    monkeypatch.setattr(mcp_auth, "resolve_user_by_id", _resolve_user_by_id)
    org_ip_allowlists[str(denied_org)] = compile_allowlist(
        enabled=True, cidrs=["203.0.113.0/24"]
    )
    client_ip("198.51.100.9")

    assert await mcp_auth.list_workspaces_for_request() == [workspaces[0]]

    is_superuser = True
    assert await mcp_auth.list_workspaces_for_request() == workspaces


def _idp_callback_request(query: str) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/auth/callback",
            "query_string": query.encode(),
            "headers": [],
        }
    )


@pytest.mark.anyio
async def test_idp_callback_forwards_access_denied_to_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = _build_test_auth(monkeypatch)
    await auth._transaction_store.put(
        key="txn-denied",
        value=OAuthTransaction(
            txn_id="txn-denied",
            client_id="client-1",
            client_redirect_uri="http://127.0.0.1:33418/callback?keep=1",
            client_state="client-state",
            code_challenge="challenge",
            code_challenge_method="S256",
            scopes=["openid"],
            created_at=time.time(),
        ),
    )

    response = await auth._handle_idp_callback(
        _idp_callback_request(
            "error=access_denied&error_description=User+denied&state=txn-denied"
        )
    )

    assert isinstance(response, RedirectResponse)
    location = urlsplit(response.headers["location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == (
        "http://127.0.0.1:33418/callback"
    )
    assert parse_qs(location.query) == {
        "keep": ["1"],
        "error": ["access_denied"],
        "error_description": ["User denied"],
        "state": ["client-state"],
    }
    assert await auth._transaction_store.get(key="txn-denied") is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    "query",
    [
        pytest.param("error=access_denied&state=unknown-txn", id="unknown-txn"),
        pytest.param("error=server_error&state=txn", id="other-error"),
    ],
)
async def test_idp_callback_keeps_error_page_when_not_forwardable(
    monkeypatch: pytest.MonkeyPatch,
    query: str,
) -> None:
    auth = _build_test_auth(monkeypatch)

    response = await auth._handle_idp_callback(_idp_callback_request(query))

    assert isinstance(response, HTMLResponse)
    assert response.status_code == 400


_PRIVATE_KEY_JWT_CLIENT_ID = "https://chatgpt-client.example.test/oauth/client.json"
_PRIVATE_KEY_JWT_JWKS_URI = "https://chatgpt-client.example.test/oauth/jwks.json"
_PRIVATE_KEY_JWT_REDIRECT_URI = "https://chatgpt-client.example.test/oauth/callback"
_PUBLIC_CIMD_CLIENT_ID = "https://claude-client.example.test/oauth/client.json"
_PUBLIC_CIMD_REDIRECT_URI = "https://claude-client.example.test/oauth/callback"
_SPOOFED_CIMD_URL = "https://spoofed-client.example.test/oauth/client.json"
_PRIVATE_JWKS_CIMD_URL = "https://private-jwks-client.example.test/oauth/client.json"
_JWT_BEARER_ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
_TEST_SIGNING_KID = "test-signing-key"
_PKCE_VERIFIER = "synthetic-pkce-verifier-for-unit-tests-0123456789abcdef"
_MCP_TOKEN_ENDPOINT = "https://mcp.example.com/token"


def _generate_rsa_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _public_jwks(key: rsa.RSAPrivateKey) -> dict[str, object]:
    public_jwk = RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    public_jwk.update(kid=_TEST_SIGNING_KID, alg="RS256", use="sig")
    return {"keys": [public_jwk]}


def _client_assertion(
    key: rsa.RSAPrivateKey,
    *,
    client_id: str = _PRIVATE_KEY_JWT_CLIENT_ID,
    audience: str = _MCP_TOKEN_ENDPOINT,
    issued_at: float | None = None,
    lifetime_seconds: int = 60,
) -> str:
    now = int(issued_at if issued_at is not None else time.time())
    return jwt.encode(
        {
            "iss": client_id,
            "sub": client_id,
            "aud": audience,
            "iat": now,
            "exp": now + lifetime_seconds,
            "jti": uuid.uuid4().hex,
        },
        key,
        algorithm="RS256",
        headers={"kid": _TEST_SIGNING_KID},
    )


def _unsigned_id_token(claims: dict[str, object]) -> str:
    def _segment(value: dict[str, object]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    return f"{_segment({'alg': 'none'})}.{_segment(claims)}."


async def _seed_authorization_code(
    auth: mcp_auth.OIDCProxy, *, client_id: str, redirect_uri: str
) -> str:
    code = uuid.uuid4().hex
    now = time.time()
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(_PKCE_VERIFIER.encode()).digest())
        .decode()
        .rstrip("=")
    )
    await auth._code_store.put(
        key=code,
        value=ClientCode(
            code=code,
            client_id=client_id,
            redirect_uri=redirect_uri,
            code_challenge=challenge,
            code_challenge_method="S256",
            scopes=["openid", "profile", "email"],
            idp_tokens={
                "access_token": "synthetic-upstream-access-token",
                "token_type": "Bearer",
                "expires_in": 3600,
                "id_token": _unsigned_id_token({"email": "user@example.test"}),
            },
            expires_at=now + 60,
            created_at=now,
        ),
        ttl=60,
    )
    return code


def _install_cimd_clients(
    monkeypatch: pytest.MonkeyPatch,
    auth: mcp_auth.OIDCProxy,
    *,
    jwks: dict[str, object],
) -> list[str]:
    """Serve synthetic CIMD documents and a JWKS without network access.

    Only DNS and the HTTP response bytes are replaced. FastMCP's CIMD fetcher
    (``client_id`` match, ``jwks_uri`` SSRF check), CIMD client resolution,
    ``PrivateKeyJWTClientAuthenticator``, ``JWTVerifier`` and the token handler
    run unchanged. Returns the list of fetched JWKS URLs.
    """
    private_key_jwt_document: dict[str, object] = {
        "client_id": _PRIVATE_KEY_JWT_CLIENT_ID,
        "client_name": "ChatGPT-shaped test client",
        "redirect_uris": [_PRIVATE_KEY_JWT_REDIRECT_URI],
        "token_endpoint_auth_method": "private_key_jwt",
        "token_endpoint_auth_methods_supported": ["none", "private_key_jwt"],
        "token_endpoint_auth_signing_alg": "RS256",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "jwks_uri": _PRIVATE_KEY_JWT_JWKS_URI,
    }
    documents: dict[str, dict[str, object]] = {
        _PRIVATE_KEY_JWT_CLIENT_ID: private_key_jwt_document,
        _PUBLIC_CIMD_CLIENT_ID: {
            "client_id": _PUBLIC_CIMD_CLIENT_ID,
            "client_name": "Claude-shaped test client",
            "redirect_uris": [_PUBLIC_CIMD_REDIRECT_URI],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        },
        # Hosted elsewhere but claims to be the ChatGPT-shaped client.
        _SPOOFED_CIMD_URL: private_key_jwt_document,
        # Points the JWKS fetch at a host that resolves to a private address.
        _PRIVATE_JWKS_CIMD_URL: {
            **private_key_jwt_document,
            "client_id": _PRIVATE_JWKS_CIMD_URL,
            "jwks_uri": "https://internal.example.test/jwks.json",
        },
    }
    jwks_fetches: list[str] = []

    async def _resolve_hostname(hostname: str, port: int = 443) -> list[str]:
        # Public address for synthetic client hosts; never dialled because the
        # fetches below are stubbed.
        return ["10.0.0.5"] if hostname.startswith("internal.") else ["1.1.1.1"]

    async def _fetch_cimd_response(url: str, **_kwargs: object) -> SSRFFetchResponse:
        return SSRFFetchResponse(
            content=json.dumps(documents[url]).encode(),
            status_code=200,
            headers={"content-type": "application/json"},
        )

    async def _fetch_jwks(url: str, **_kwargs: object) -> bytes:
        jwks_fetches.append(url)
        assert url == _PRIVATE_KEY_JWT_JWKS_URI
        return json.dumps(jwks).encode()

    monkeypatch.setattr("fastmcp.server.auth.ssrf.resolve_hostname", _resolve_hostname)
    monkeypatch.setattr(
        "fastmcp.server.auth.cimd.ssrf_safe_fetch_response", _fetch_cimd_response
    )
    monkeypatch.setattr(
        "fastmcp.server.auth.providers.jwt.ssrf_safe_fetch", _fetch_jwks
    )
    return jwks_fetches


def _token_http_client(auth: mcp_auth.OIDCProxy) -> httpx.AsyncClient:
    app = FastMCP("test", auth=auth).http_app(path="/mcp", transport="streamable-http")
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://mcp.example.com"
    )


async def _post_private_key_jwt_token_request(
    auth: mcp_auth.OIDCProxy,
    *,
    assertion: str | None,
    client_id: str = _PRIVATE_KEY_JWT_CLIENT_ID,
) -> httpx.Response:
    code = await _seed_authorization_code(
        auth,
        client_id=client_id,
        redirect_uri=_PRIVATE_KEY_JWT_REDIRECT_URI,
    )
    form = {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "code": code,
        "redirect_uri": _PRIVATE_KEY_JWT_REDIRECT_URI,
        "code_verifier": _PKCE_VERIFIER,
    }
    if assertion is not None:
        form |= {
            "client_assertion_type": _JWT_BEARER_ASSERTION_TYPE,
            "client_assertion": assertion,
        }
    async with _token_http_client(auth) as client:
        return await client.post("/token", data=form)


def test_token_endpoint_url_matches_advertised_token_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Assertions are checked against the ``token_endpoint`` clients discover."""
    auth = _build_test_auth(monkeypatch)
    client = TestClient(
        FastMCP("test", auth=auth).http_app(path="/mcp", transport="streamable-http")
    )

    metadata = client.get("/.well-known/oauth-authorization-server").json()

    assert metadata["token_endpoint"] == _MCP_TOKEN_ENDPOINT
    assert auth.token_endpoint_url == _MCP_TOKEN_ENDPOINT


@pytest.mark.anyio
async def test_private_key_jwt_cimd_client_exchanges_code_with_signed_assertion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = _build_test_auth(monkeypatch)
    key = _generate_rsa_key()
    jwks_fetches = _install_cimd_clients(monkeypatch, auth, jwks=_public_jwks(key))

    response = await _post_private_key_jwt_token_request(
        auth, assertion=_client_assertion(key)
    )

    assert response.status_code == 200, response.json()
    payload = response.json()
    assert payload["access_token"]
    assert payload["token_type"].lower() == "bearer"
    assert jwks_fetches == [_PRIVATE_KEY_JWT_JWKS_URI]


@pytest.mark.anyio
async def test_private_key_jwt_cimd_client_rejects_replayed_assertion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reused ``jti`` is rejected by the same server process.

    FastMCP keeps the ``jti`` cache in process memory, so this does not cover
    replay across MCP replicas. Codes stay single-use and PKCE-bound there.
    """
    auth = _build_test_auth(monkeypatch)
    key = _generate_rsa_key()
    _install_cimd_clients(monkeypatch, auth, jwks=_public_jwks(key))
    assertion = _client_assertion(key)

    first = await _post_private_key_jwt_token_request(auth, assertion=assertion)
    replay = await _post_private_key_jwt_token_request(auth, assertion=assertion)

    assert first.status_code == 200, first.json()
    assert replay.status_code == 401
    assert "replay" in replay.json()["error_description"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "case",
    [
        pytest.param("bad_signature", id="bad-signature"),
        pytest.param("wrong_audience", id="wrong-audience"),
        pytest.param("expired", id="expired"),
        pytest.param("missing_assertion", id="missing-assertion"),
    ],
)
async def test_private_key_jwt_cimd_client_rejects_invalid_client_auth(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    """Bad assertions, and a ``none``-style request, fail closed."""
    auth = _build_test_auth(monkeypatch)
    key = _generate_rsa_key()
    _install_cimd_clients(monkeypatch, auth, jwks=_public_jwks(key))
    match case:
        case "bad_signature":
            assertion = _client_assertion(_generate_rsa_key())
        case "wrong_audience":
            assertion = _client_assertion(
                key, audience="https://other-server.example.test/token"
            )
        case "expired":
            assertion = _client_assertion(key, issued_at=time.time() - 600)
        case _:
            assertion = None

    response = await _post_private_key_jwt_token_request(auth, assertion=assertion)

    assert response.status_code == 401
    assert response.json()["error"] == "invalid_client"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "client_id",
    [
        pytest.param(_SPOOFED_CIMD_URL, id="client-id-mismatch"),
        pytest.param(_PRIVATE_JWKS_CIMD_URL, id="private-jwks-uri"),
    ],
)
async def test_private_key_jwt_rejects_unverifiable_cimd_document(
    monkeypatch: pytest.MonkeyPatch,
    client_id: str,
) -> None:
    """A CIMD document that fails FastMCP's fetch checks never authenticates.

    The assertion is validly signed for the requested client, so the only
    thing that can reject it is CIMD client resolution.
    """
    auth = _build_test_auth(monkeypatch)
    key = _generate_rsa_key()
    jwks_fetches = _install_cimd_clients(monkeypatch, auth, jwks=_public_jwks(key))

    response = await _post_private_key_jwt_token_request(
        auth,
        assertion=_client_assertion(key, client_id=client_id),
        client_id=client_id,
    )

    assert response.status_code == 401
    assert response.json()["error"] == "invalid_client"
    assert response.json()["error_description"] == "Invalid client_id"
    assert jwks_fetches == []


@pytest.mark.anyio
async def test_public_cimd_client_exchanges_code_without_client_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = _build_test_auth(monkeypatch)
    _install_cimd_clients(monkeypatch, auth, jwks={"keys": []})
    code = await _seed_authorization_code(
        auth,
        client_id=_PUBLIC_CIMD_CLIENT_ID,
        redirect_uri=_PUBLIC_CIMD_REDIRECT_URI,
    )

    async with _token_http_client(auth) as client:
        response = await client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "client_id": _PUBLIC_CIMD_CLIENT_ID,
                "code": code,
                "redirect_uri": _PUBLIC_CIMD_REDIRECT_URI,
                "code_verifier": _PKCE_VERIFIER,
            },
        )

    assert response.status_code == 200, response.json()
    assert response.json()["access_token"]
