from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import get_args
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from tracecat.agent.channels.legacy import (
    dependencies as legacy_dependencies,
)
from tracecat.agent.channels.legacy import (
    management_router,
)
from tracecat.agent.channels.legacy import (
    router as legacy_router,
)
from tracecat.agent.channels.legacy.dependencies import has_legacy_channels_access
from tracecat.agent.channels.legacy.management_router import (
    start_slack_oauth,
    update_channel_token,
)
from tracecat.agent.channels.legacy.router import (
    _is_workspace_on_legacy_channels,
    handle_channel_event,
    handle_slack_oauth_callback,
)
from tracecat.agent.channels.legacy.schemas import (
    AgentChannelTokenUpdate,
    ChannelType,
    SlackChannelTokenConfig,
    SlackOAuthStartRequest,
    ValidatedChannelToken,
)
from tracecat.api.app import entitlement_exception_handler
from tracecat.auth.dependencies import WorkspaceActorRouteRole
from tracecat.auth.types import Role
from tracecat.db.engine import get_async_session
from tracecat.exceptions import (
    EntitlementRequired,
    TracecatConflictError,
    TracecatNotFoundError,
)
from tracecat.tiers.enums import Entitlement


class _AsyncContext:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, exc_type, exc, tb):
        return None


def _role() -> Role:
    return Role(
        type="service",
        service_id="tracecat-api",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        scopes=frozenset({"agent:update"}),
    )


def _oauth_start_params() -> SlackOAuthStartRequest:
    return SlackOAuthStartRequest(
        token_id=uuid.uuid4(),
        agent_preset_id=uuid.uuid4(),
        client_id="client-id",
        client_secret="client-secret",
        signing_secret="signing-secret",
        return_url="https://app.tracecat.com/settings",
    )


async def _start_oauth_error(
    params: SlackOAuthStartRequest, service: object
) -> HTTPException:
    with patch(
        "tracecat.agent.channels.legacy.management_router.AgentChannelService",
        return_value=service,
    ):
        with pytest.raises(HTTPException) as exc_info:
            oauth_start_fn = getattr(
                start_slack_oauth, "__wrapped__", start_slack_oauth
            )
            await oauth_start_fn(params=params, role=_role(), session=AsyncMock())
    return exc_info.value


@pytest.mark.anyio
async def test_start_slack_oauth_rejects_mismatched_token_preset() -> None:
    params = _oauth_start_params()
    mock_service = AsyncMock()
    mock_service.get_token.return_value = SimpleNamespace(
        id=params.token_id,
        agent_preset_id=uuid.uuid4(),
    )

    error = await _start_oauth_error(params, mock_service)

    assert error.status_code == 400
    assert "does not match the requested agent preset" in error.detail


@pytest.mark.anyio
async def test_start_slack_oauth_returns_404_for_missing_token() -> None:
    mock_service = AsyncMock()
    mock_service.get_token.return_value = None

    error = await _start_oauth_error(_oauth_start_params(), mock_service)

    assert error.status_code == 404


@pytest.mark.anyio
async def test_start_slack_oauth_returns_404_for_soft_deleted_existing_token() -> None:
    """Slack OAuth updates reject tokens whose preset is soft-deleted."""
    params = _oauth_start_params()
    existing_token = SimpleNamespace(
        id=params.token_id,
        agent_preset_id=params.agent_preset_id,
        channel_type="slack",
        config={},
    )
    mock_service = MagicMock()
    mock_service.get_token = AsyncMock(return_value=existing_token)
    mock_service.parse_stored_channel_config.return_value = SlackChannelTokenConfig(
        slack_bot_token="__tracecat_pending_bot_token__",
        slack_client_id="old-client-id",
        slack_client_secret="old-client-secret",
        slack_signing_secret="old-signing-secret",
    )
    mock_service.update_token = AsyncMock(
        side_effect=TracecatNotFoundError(
            "Agent preset with ID 'deleted-preset' not found in workspace"
        )
    )

    error = await _start_oauth_error(params, mock_service)

    assert error.status_code == 404
    assert "not found in workspace" in error.detail


@pytest.mark.anyio
async def test_slack_oauth_callback_rejects_soft_deleted_preset_before_exchange() -> (
    None
):
    """Slack OAuth callbacks stop before token exchange for soft-deleted presets."""
    token_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    preset_id = uuid.uuid4()
    return_url = "https://app.tracecat.com/settings"
    role = Role(
        type="service",
        service_id="tracecat-api",
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        scopes=frozenset({"agent:update"}),
    )
    token = SimpleNamespace(
        id=token_id,
        workspace_id=workspace_id,
        agent_preset_id=preset_id,
        channel_type="slack",
        config={},
    )
    service_instances = []

    class FakeAgentChannelService:
        @classmethod
        def parse_slack_oauth_state(cls, state: str) -> dict[str, str]:
            assert state == "state"
            return {
                "token_id": str(token_id),
                "workspace_id": str(workspace_id),
                "return_url": return_url,
            }

        def __init__(self, session, role):
            self.session = session
            self.role = role
            self.exchange_slack_oauth_code = AsyncMock(return_value="xoxb-new-token")
            self.update_token = AsyncMock()
            service_instances.append(self)

        async def get_token(self, requested_token_id: uuid.UUID):
            assert requested_token_id == token_id
            return token

        async def require_active_preset_for_token(self, token_arg, *, lock: bool):
            assert token_arg is token
            assert lock is True
            raise TracecatNotFoundError(
                f"Agent preset with ID '{preset_id}' not found in workspace"
            )

        def parse_stored_channel_config(self, *args, **kwargs):
            raise AssertionError(
                "Slack config should not be parsed before preset check"
            )

    with (
        patch(
            "tracecat.agent.channels.legacy.router.AgentChannelService",
            FakeAgentChannelService,
        ),
        patch(
            "tracecat.agent.channels.legacy.router.get_async_session_context_manager",
            return_value=_AsyncContext(AsyncMock()),
        ),
        patch(
            "tracecat.agent.channels.legacy.router._resolve_service_role_for_workspace",
            AsyncMock(return_value=role),
        ),
        patch(
            "tracecat.agent.channels.legacy.router.config.TRACECAT__PUBLIC_APP_URL",
            "https://app.tracecat.com",
        ),
    ):
        response = await handle_slack_oauth_callback(
            code="auth-code",
            state="state",
            error=None,
            error_description=None,
        )

    assert len(service_instances) == 1
    service_instances[0].exchange_slack_oauth_code.assert_not_awaited()
    service_instances[0].update_token.assert_not_awaited()
    location = response.headers["location"]
    query = parse_qs(urlparse(location).query)
    assert "slack_connect=error" in location
    assert query["slack_message"] == ["Channel configuration is no longer active"]
    assert str(preset_id) not in location


@pytest.mark.anyio
async def test_slack_oauth_callback_redirects_with_error_on_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = MagicMock(
        get_token=AsyncMock(
            return_value=SimpleNamespace(channel_type="slack", config={})
        ),
        require_active_preset_for_token=AsyncMock(),
        parse_stored_channel_config=MagicMock(
            return_value=SimpleNamespace(
                slack_client_id="cid",
                slack_client_secret="csec",
                slack_signing_secret="ssec",
            )
        ),
        exchange_slack_oauth_code=AsyncMock(return_value="xoxb-token"),
        update_token=AsyncMock(side_effect=TracecatConflictError("preview conflict")),
    )
    service_cls = MagicMock(return_value=service)
    service_cls.parse_slack_oauth_state.return_value = {
        "token_id": str(uuid.uuid4()),
        "workspace_id": str(uuid.uuid4()),
        "return_url": "https://app.tracecat.com/settings",
    }
    monkeypatch.setattr(legacy_router, "AgentChannelService", service_cls)
    monkeypatch.setattr(
        legacy_router,
        "get_async_session_context_manager",
        lambda: _AsyncContext(AsyncMock()),
    )
    monkeypatch.setattr(
        legacy_router,
        "_resolve_service_role_for_workspace",
        AsyncMock(return_value=_role()),
    )
    monkeypatch.setattr(
        legacy_router.config, "TRACECAT__PUBLIC_APP_URL", "https://app.tracecat.com"
    )

    response = await handle_slack_oauth_callback(
        code="code", state="state", error=None, error_description=None
    )

    query = parse_qs(urlparse(response.headers["location"]).query)
    assert query == {"slack_connect": ["error"], "slack_message": ["preview conflict"]}


@pytest.mark.anyio
async def test_update_channel_token_returns_404_for_soft_deleted_preset() -> None:
    """Channel token updates surface soft-deleted presets as not found."""
    role = _role()
    token_id = uuid.uuid4()
    existing_token = SimpleNamespace(
        id=token_id,
        agent_preset_id=uuid.uuid4(),
    )
    mock_service = AsyncMock()
    mock_service.get_token.return_value = existing_token
    mock_service.update_token.side_effect = TracecatNotFoundError(
        "Agent preset not found in workspace"
    )

    with patch(
        "tracecat.agent.channels.legacy.management_router.AgentChannelService",
        return_value=mock_service,
    ):
        with pytest.raises(HTTPException) as exc_info:
            update_token_fn = getattr(
                update_channel_token, "__wrapped__", update_channel_token
            )
            await update_token_fn(
                token_id=token_id,
                params=AgentChannelTokenUpdate(is_active=True),
                role=role,
                session=AsyncMock(),
            )

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Agent preset not found in workspace"


@pytest.mark.anyio
async def test_handle_channel_event_ignores_events_without_agent_channels() -> None:
    validated_token = MagicMock(spec=ValidatedChannelToken)
    validated_token.workspace_id = uuid.uuid4()
    background_tasks = MagicMock()

    with (
        patch(
            "tracecat.agent.channels.legacy.router.validate_channel_token",
            AsyncMock(return_value=validated_token),
        ),
        patch(
            "tracecat.agent.channels.legacy.router._is_workspace_on_legacy_channels",
            AsyncMock(return_value=False),
        ),
    ):
        response = await handle_channel_event(
            channel_type=ChannelType.SLACK,
            token="token",
            request=MagicMock(),
            background_tasks=background_tasks,
            session=AsyncMock(),
        )

    assert getattr(response, "status_code", None) == 200
    background_tasks.add_task.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("granted", "allowed"),
    [
        (set(), False),
        ({Entitlement.AGENT_CHANNELS}, True),
        ({Entitlement.AGENT_CHANNELS_PREVIEW}, True),
        ({Entitlement.AGENT_CHANNELS, Entitlement.AGENT_CHANNELS_PREVIEW}, True),
    ],
    ids=["none", "legacy-only", "preview-only", "both"],
)
async def test_has_legacy_channels_access_entitlement_matrix(
    monkeypatch: pytest.MonkeyPatch,
    granted: set[Entitlement],
    allowed: bool,
) -> None:
    seen: list[Entitlement] = []

    async def fake_is_org_entitled(
        _session: object,
        _org: uuid.UUID,
        entitlement: Entitlement,
    ) -> bool:
        seen.append(entitlement)
        return entitlement in granted

    monkeypatch.setattr(legacy_dependencies, "is_org_entitled", fake_is_org_entitled)

    result = await has_legacy_channels_access(AsyncMock(), uuid.uuid4())

    assert result is allowed
    if Entitlement.AGENT_CHANNELS_PREVIEW in granted:
        assert seen == [Entitlement.AGENT_CHANNELS_PREVIEW]


@pytest.mark.anyio
async def test_is_workspace_on_legacy_channels_returns_false_for_missing_workspace() -> (
    None
):
    session = AsyncMock()
    session.execute.return_value = MagicMock(
        scalar_one_or_none=MagicMock(return_value=None)
    )
    helper = AsyncMock(return_value=True)

    with patch(
        "tracecat.agent.channels.legacy.router.has_legacy_channels_access", helper
    ):
        assert (
            await _is_workspace_on_legacy_channels(session, workspace_id=uuid.uuid4())
            is False
        )

    helper.assert_not_awaited()


def _make_management_client(role: Role) -> TestClient:
    app = FastAPI()
    app.include_router(management_router.router)
    app.add_exception_handler(EntitlementRequired, entitlement_exception_handler)
    role_dependency = get_args(WorkspaceActorRouteRole)[1].dependency
    app.dependency_overrides[role_dependency] = lambda: role
    app.dependency_overrides[get_async_session] = lambda: AsyncMock()
    return TestClient(app)


def _user_role() -> Role:
    return Role(
        type="user",
        service_id="tracecat-api",
        user_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        scopes=frozenset({"agent:read", "agent:update"}),
    )


@pytest.mark.parametrize(
    ("granted", "expected_status"),
    [
        (set(), 403),
        ({Entitlement.AGENT_CHANNELS_PREVIEW}, 200),
    ],
    ids=["none", "preview-only"],
)
def test_management_gate_admits_preview_only_and_rejects_none(
    monkeypatch: pytest.MonkeyPatch,
    granted: set[Entitlement],
    expected_status: int,
) -> None:
    async def fake_is_org_entitled(
        _session: object,
        _org_id: uuid.UUID,
        entitlement: Entitlement,
    ) -> bool:
        return entitlement in granted

    monkeypatch.setattr(legacy_dependencies, "is_org_entitled", fake_is_org_entitled)
    mock_service = MagicMock(list_tokens=AsyncMock(return_value=[]))
    service_ctor = MagicMock(return_value=mock_service)
    monkeypatch.setattr(management_router, "AgentChannelService", service_ctor)

    response = _make_management_client(_user_role()).get("/agent/channels/tokens")

    assert response.status_code == expected_status
    if expected_status == 403:
        body = response.json()
        assert body["type"] == "EntitlementRequired"
        assert body["detail"]["entitlement"] == Entitlement.AGENT_CHANNELS.value
        service_ctor.assert_not_called()
    else:
        assert response.json() == []
        service_ctor.assert_called_once()


def test_create_channel_token_maps_conflict_to_409(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        management_router,
        "has_legacy_channels_access",
        AsyncMock(return_value=True),
    )
    mock_service = MagicMock(
        create_token=AsyncMock(
            side_effect=TracecatConflictError("preview blocks legacy token creation")
        )
    )
    monkeypatch.setattr(
        management_router, "AgentChannelService", MagicMock(return_value=mock_service)
    )

    response = _make_management_client(_user_role()).post(
        "/agent/channels/tokens",
        json={
            "agent_preset_id": str(uuid.uuid4()),
            "channel_type": "slack",
            "config": {
                "slack_bot_token": "xoxb-token",
                "slack_signing_secret": "signing-secret",
            },
            "is_active": True,
        },
    )

    assert response.status_code == 409
    assert response.json() == {"detail": "preview blocks legacy token creation"}
