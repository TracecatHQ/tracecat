"""OAuth callback regressions using the real token exchange and mocked I/O."""

import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from authlib.integrations.httpx_client import AsyncOAuth2Client
from fastapi import HTTPException
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config
from tracecat.auth.types import Role
from tracecat.contexts import ctx_role
from tracecat.db.models import MCPIntegration, OAuthIntegration, OAuthStateDB
from tracecat.integrations import router
from tracecat.integrations.enums import MCPAuthType, OAuthGrantType
from tracecat.integrations.providers.base import AuthorizationCodeOAuthProvider
from tracecat.integrations.providers.github.oauth import GitHubOAuthProvider
from tracecat.integrations.providers.slack.oauth import SlackOAuthProvider
from tracecat.integrations.schemas import ProviderConfig, ProviderKey
from tracecat.integrations.service import (
    IntegrationService,
    MCPOAuthDiscoveryEndpoints,
    MCPOAuthRegistrationResult,
)
from tracecat.logger import logger


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@dataclass(frozen=True, slots=True)
class CallbackContext:
    session: AsyncMock
    service: MagicMock
    provider: AuthorizationCodeOAuthProvider
    role: Role
    state: OAuthStateDB
    fetch_token: AsyncMock
    logs: list[str]


@pytest.fixture(
    params=[GitHubOAuthProvider, SlackOAuthProvider], ids=["github", "slack"]
)
def callback_context(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Iterator[CallbackContext]:
    provider_impl: type[AuthorizationCodeOAuthProvider] = request.param
    role = Role(type="user", user_id=uuid.uuid4(), service_id="tracecat-api")
    state = OAuthStateDB(
        state=uuid.uuid4(),
        user_id=role.user_id,
        workspace_id=uuid.uuid4(),
        provider_id=provider_impl.id,
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
        code_verifier="synthetic-pkce-verifier",
    )
    session = AsyncMock(spec=AsyncSession)
    session.get.return_value = state
    service = MagicMock(spec=IntegrationService)
    service._is_custom_mcp_oauth_provider.return_value = False
    service.resolve_provider_impl.return_value = provider_impl
    provider = provider_impl(client_id="synthetic-client")
    fetch_token = AsyncMock(
        return_value={
            "access_token": "synthetic-access-token",
            "refresh_token": "synthetic-refresh-token",
            "expires_in": 1800,
            "scope": " ".join(provider.requested_scopes),
        }
    )
    if provider_impl is SlackOAuthProvider:
        fetch_token.return_value = {"authed_user": fetch_token.return_value}
    monkeypatch.setattr(provider.client, "fetch_token", fetch_token)
    monkeypatch.setattr(provider_impl, "instantiate", AsyncMock(return_value=provider))
    monkeypatch.setattr(router, "IntegrationService", MagicMock(return_value=service))
    monkeypatch.setattr(config, "TRACECAT__RLS_MODE", config.RLSMode.OFF)
    monkeypatch.setattr(config, "TRACECAT__PUBLIC_APP_URL", "https://tracecat.test")
    logs: list[str] = []
    sink = logger.add(logs.append, format="{level} {message} {extra}")
    role_token = ctx_role.set(None)
    try:
        yield CallbackContext(
            session, service, provider, role, state, fetch_token, logs
        )
    finally:
        ctx_role.reset(role_token)
        logger.remove(sink)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("failure", "expected_status"),
    [
        ("invalid_client", 400),
        ("invalid_grant", 400),
        ("connect", 502),
        ("timeout", 502),
        ("status", 502),
    ],
)
async def test_token_exchange_failures_are_safe(
    callback_context: CallbackContext, failure: str, expected_status: int
) -> None:
    context = callback_context
    sensitive = "synthetic-provider-detail-with-secret"
    # Exercise authlib's actual OAuth response parsing for provider rejections.
    if failure in {"invalid_client", "invalid_grant"}:
        context.fetch_token.side_effect = lambda *args, **kwargs: (
            context.provider.client.parse_response_token(
                httpx.Response(
                    400, json={"error": failure, "error_description": sensitive}
                )
            )
        )
    elif failure == "connect":
        context.fetch_token.side_effect = httpx.ConnectError(sensitive)
    elif failure == "timeout":
        context.fetch_token.side_effect = httpx.ReadTimeout(sensitive)
    else:
        request = httpx.Request("POST", f"https://provider.test/token?code={sensitive}")
        context.fetch_token.side_effect = httpx.HTTPStatusError(
            sensitive, request=request, response=httpx.Response(503, text=sensitive)
        )

    with pytest.raises(HTTPException) as caught:
        await router.oauth_callback(
            session=context.session,
            role=context.role,
            code="synthetic-code",
            state=str(context.state.state),
        )

    assert caught.value.status_code == expected_status
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert sensitive not in str(caught.value.detail)
    assert sensitive not in "".join(context.logs)
    assert sum("WARNING" in line for line in context.logs) == 1
    assert not any("ERROR" in line for line in context.logs)
    context.service.store_integration.assert_not_awaited()
    context.session.delete.assert_awaited_once_with(context.state)
    context.session.commit.assert_awaited_once()


@pytest.mark.anyio
async def test_successful_callback_stores_tokens_and_redirects(
    callback_context: CallbackContext,
) -> None:
    context = callback_context
    result = await router.oauth_callback(
        session=context.session,
        role=context.role,
        code="synthetic-code",
        state=str(context.state.state),
    )

    assert result.status == "connected"
    assert result.provider_id == context.provider.id
    assert result.redirect_url == (
        f"https://tracecat.test/workspaces/{context.state.workspace_id}/integrations"
    )
    context.fetch_token.assert_awaited_once_with(
        context.provider.token_endpoint,
        code="synthetic-code",
        state=str(context.state.state),
        code_verifier="synthetic-pkce-verifier",
    )
    context.service.store_integration.assert_awaited_once()
    stored = context.service.store_integration.call_args.kwargs
    assert stored["user_id"] == context.role.user_id
    assert stored["access_token"] == SecretStr("synthetic-access-token")
    assert stored["refresh_token"] == SecretStr("synthetic-refresh-token")
    assert stored["expires_in"] == 1800
    assert stored["scope"] == " ".join(context.provider.requested_scopes)


@pytest.mark.anyio
async def test_unexpected_exchange_error_is_not_reclassified(
    callback_context: CallbackContext,
) -> None:
    context = callback_context
    failure = RuntimeError("synthetic-unexpected-error")
    context.fetch_token.side_effect = failure

    with pytest.raises(RuntimeError) as caught:
        await router.oauth_callback(
            session=context.session,
            role=context.role,
            code="synthetic-code",
            state=str(context.state.state),
        )

    assert caught.value is failure
    context.service.store_integration.assert_not_awaited()


@pytest.mark.anyio
async def test_callback_resolves_scopes_for_state_workspace(
    callback_context: CallbackContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = callback_context
    workspace_scopes = frozenset({"integration:create", "integration:read"})
    compute_scopes = AsyncMock(return_value=workspace_scopes)
    monkeypatch.setattr(router, "compute_effective_scopes", compute_scopes)

    await router.oauth_callback(
        session=context.session,
        role=context.role,
        code="synthetic-code",
        state=str(context.state.state),
    )

    compute_scopes.assert_awaited_once()
    assert compute_scopes.await_args is not None
    resolved_for = compute_scopes.await_args.args[0]
    assert resolved_for.workspace_id == context.state.workspace_id
    service_factory = cast(MagicMock, router.IntegrationService)
    service_role = service_factory.call_args.kwargs["role"]
    assert service_role.workspace_id == context.state.workspace_id
    assert service_role.scopes == workspace_scopes
    current_role = ctx_role.get()
    assert current_role is not None
    assert current_role.scopes == workspace_scopes


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("failure", "expected_status"),
    [
        ("invalid_client", 400),
        ("invalid_grant", 400),
        ("connect", 502),
        ("timeout", 502),
        ("status", 502),
    ],
)
async def test_custom_mcp_oauth_callback_failures_are_safe(
    monkeypatch: pytest.MonkeyPatch, failure: str, expected_status: int
) -> None:
    role = Role(type="user", user_id=uuid.uuid4(), service_id="tracecat-api")
    state = OAuthStateDB(
        state=uuid.uuid4(),
        user_id=role.user_id,
        workspace_id=uuid.uuid4(),
        provider_id="custom_mcp_synthetic",
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
        code_verifier="synthetic-pkce-verifier",
    )
    session = AsyncMock(spec=AsyncSession)
    session.get.return_value = state
    service = MagicMock(spec=IntegrationService)
    service._is_custom_mcp_oauth_provider.return_value = True
    sensitive = "synthetic-mcp-provider-detail-with-secret"
    oauth_client = AsyncOAuth2Client(client_id="synthetic-client")
    if failure in {"invalid_client", "invalid_grant"}:
        service.complete_mcp_oauth_discovery_callback = AsyncMock(
            side_effect=lambda **kwargs: oauth_client.parse_response_token(
                httpx.Response(
                    400, json={"error": failure, "error_description": sensitive}
                )
            )
        )
    elif failure == "connect":
        service.complete_mcp_oauth_discovery_callback = AsyncMock(
            side_effect=httpx.ConnectError(sensitive)
        )
    elif failure == "timeout":
        service.complete_mcp_oauth_discovery_callback = AsyncMock(
            side_effect=httpx.ReadTimeout(sensitive)
        )
    else:
        request = httpx.Request("POST", f"https://provider.test/token?code={sensitive}")
        service.complete_mcp_oauth_discovery_callback = AsyncMock(
            side_effect=httpx.HTTPStatusError(
                sensitive, request=request, response=httpx.Response(503, text=sensitive)
            )
        )
    monkeypatch.setattr(router, "IntegrationService", MagicMock(return_value=service))
    monkeypatch.setattr(
        router,
        "compute_effective_scopes",
        AsyncMock(return_value=frozenset({"integration:create"})),
    )
    monkeypatch.setattr(config, "TRACECAT__RLS_MODE", config.RLSMode.OFF)
    logs: list[str] = []
    sink = logger.add(logs.append, format="{level} {message} {extra}")
    role_token = ctx_role.set(None)
    try:
        with pytest.raises(HTTPException) as caught:
            await router.oauth_callback(
                session=session,
                role=role,
                code="synthetic-code",
                state=str(state.state),
            )
    finally:
        ctx_role.reset(role_token)
        logger.remove(sink)

    assert caught.value.status_code == expected_status
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert sensitive not in str(caught.value.detail)
    assert sensitive not in "".join(logs)
    assert sum("WARNING" in line for line in logs) == 1
    assert not any("ERROR" in line for line in logs)
    session.delete.assert_awaited_once_with(state)
    session.commit.assert_awaited_once()


@pytest.mark.anyio
async def test_custom_mcp_oauth_callback_unexpected_error_is_not_reclassified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    role = Role(type="user", user_id=uuid.uuid4(), service_id="tracecat-api")
    state = OAuthStateDB(
        state=uuid.uuid4(),
        user_id=role.user_id,
        workspace_id=uuid.uuid4(),
        provider_id="custom_mcp_synthetic",
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
        code_verifier="synthetic-pkce-verifier",
    )
    session = AsyncMock(spec=AsyncSession)
    session.get.return_value = state
    service = MagicMock(spec=IntegrationService)
    service._is_custom_mcp_oauth_provider.return_value = True
    failure = RuntimeError("synthetic-unexpected-mcp-error")
    service.complete_mcp_oauth_discovery_callback = AsyncMock(side_effect=failure)
    monkeypatch.setattr(router, "IntegrationService", MagicMock(return_value=service))
    monkeypatch.setattr(
        router,
        "compute_effective_scopes",
        AsyncMock(return_value=frozenset({"integration:create"})),
    )
    monkeypatch.setattr(config, "TRACECAT__RLS_MODE", config.RLSMode.OFF)
    role_token = ctx_role.set(None)
    try:
        with pytest.raises(RuntimeError) as caught:
            await router.oauth_callback(
                session=session,
                role=role,
                code="synthetic-code",
                state=str(state.state),
            )
    finally:
        ctx_role.reset(role_token)

    assert caught.value is failure


@pytest.mark.anyio
async def test_custom_mcp_reconnect_preserves_token_endpoint_auth_method(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = Role(
        type="user",
        user_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        workspace_id=workspace_id,
        service_id="tracecat-api",
    )
    oauth_integration = OAuthIntegration(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        provider_id="custom_mcp_synthetic",
        grant_type=OAuthGrantType.AUTHORIZATION_CODE,
        token_endpoint_auth_method="client_secret_post",
    )
    mcp_integration = MCPIntegration(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        name="Synthetic MCP",
        slug="synthetic-mcp",
        server_type="http",
        server_uri="https://mcp.example.test/mcp",
        auth_type=MCPAuthType.OAUTH2,
        oauth_integration_id=oauth_integration.id,
    )
    session = AsyncMock(spec=AsyncSession)
    session.get.return_value = oauth_integration
    monkeypatch.setattr(
        config, "TRACECAT__DB_ENCRYPTION_KEY", "synthetic-db-encryption-key"
    )
    svc = IntegrationService(session, role=role)
    monkeypatch.setattr(
        svc,
        "get_provider_config",
        MagicMock(
            return_value=ProviderConfig(
                client_id="synthetic-client-id",
                client_secret=SecretStr("synthetic-client-secret"),
                authorization_endpoint="https://auth.example.test/authorize",
                token_endpoint="https://auth.example.test/token",
            )
        ),
    )
    monkeypatch.setattr(
        svc,
        "_resolve_mcp_oauth_endpoints",
        AsyncMock(
            return_value=MCPOAuthDiscoveryEndpoints(
                authorization_endpoint="https://auth.example.test/authorize",
                token_endpoint="https://auth.example.test/token",
                token_methods=["client_secret_basic", "client_secret_post"],
                registration_endpoint=None,
                resource="https://mcp.example.test/mcp",
            )
        ),
    )
    start_auth = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr(svc, "_start_custom_mcp_oauth_authorization", start_auth)

    await svc._start_existing_custom_mcp_oauth_via_tunnel(
        mcp_integration=mcp_integration
    )

    start_auth.assert_awaited_once()
    assert start_auth.await_args is not None
    registration: MCPOAuthRegistrationResult = start_auth.await_args.kwargs[
        "registration"
    ]
    assert registration.auth_method == "client_secret_post"


@pytest.mark.anyio
async def test_store_provider_config_clears_token_endpoint_auth_method_on_credential_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid.uuid4()
    role = Role(
        type="user",
        user_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        workspace_id=workspace_id,
        service_id="tracecat-api",
        scopes=frozenset({"integration:create", "integration:update"}),
    )
    existing = OAuthIntegration(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        provider_id="custom_mcp_synthetic",
        grant_type=OAuthGrantType.AUTHORIZATION_CODE,
        authorization_endpoint="https://auth.example.test/authorize",
        token_endpoint="https://auth.example.test/token",
        token_endpoint_auth_method="client_secret_post",
    )
    session = AsyncMock(spec=AsyncSession)
    session.add = MagicMock()
    monkeypatch.setattr(
        config, "TRACECAT__DB_ENCRYPTION_KEY", "synthetic-db-encryption-key"
    )
    svc = IntegrationService(session, role=role)
    monkeypatch.setattr(
        svc, "resolve_provider_impl", AsyncMock(return_value=MagicMock())
    )
    monkeypatch.setattr(svc, "get_integration", AsyncMock(return_value=existing))
    monkeypatch.setattr(
        svc,
        "encrypt_client_credential",
        MagicMock(side_effect=lambda value: f"enc:{value}"),
    )
    monkeypatch.setattr(svc, "_commit_integration", AsyncMock())
    monkeypatch.setattr(
        svc,
        "_determine_endpoints",
        MagicMock(
            return_value=(
                "https://auth.example.test/authorize",
                "https://auth.example.test/token",
            )
        ),
    )

    provider_key = ProviderKey(
        id="custom_mcp_synthetic",
        grant_type=OAuthGrantType.AUTHORIZATION_CODE,
    )

    # Updating scopes alone preserves the saved auth method.
    await svc.store_provider_config(
        provider_key=provider_key,
        requested_scopes=["mcp:read"],
    )
    assert existing.token_endpoint_auth_method == "client_secret_post"

    # Rotating only client_secret preserves the saved auth method for the same client.
    await svc.store_provider_config(
        provider_key=provider_key,
        client_secret=SecretStr("rotated-client-secret"),
    )
    assert existing.token_endpoint_auth_method == "client_secret_post"

    # Replacing client_id clears the stale auth method.
    await svc.store_provider_config(
        provider_key=provider_key,
        client_id="replacement-client-id",
        client_secret=SecretStr("replacement-client-secret"),
    )
    assert existing.token_endpoint_auth_method is None
