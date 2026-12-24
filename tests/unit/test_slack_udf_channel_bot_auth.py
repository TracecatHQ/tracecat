"""Unit tests for Slack channel bot UDF authentication and secret resolution."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import orjson
import pytest
from cryptography.fernet import Fernet
from tracecat_registry._internal.models import RegistrySecret

from tracecat.agent.channels.bots import udf_auth
from tracecat.agent.channels.bots.schemas import (
    ChannelBotAppOwner,
    ChannelBotStatus,
)
from tracecat.agent.channels.bots.udf_auth import (
    SlackChannelBotUdfAuthRead,
    SlackUdfBotToken,
    clear_slack_udf_bot_auth_if_matches,
    get_slack_udf_bot_auth,
    resolve_slack_channel_bot_token,
    set_slack_udf_bot_auth,
)
from tracecat.agent.channels.enums import ChannelBotProvider
from tracecat.auth.types import Role
from tracecat.authz.controls import ScopeDeniedError
from tracecat.contexts import ctx_role
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.secrets import secrets_manager
from tracecat.secrets.constants import DEFAULT_SECRETS_ENVIRONMENT
from tracecat.secrets.encryption import encrypt_value
from tracecat.secrets.service import SecretsService
from tracecat.validation import service as validation_service


def _make_role(
    *,
    workspace_id: uuid.UUID | None = None,
    organization_id: uuid.UUID | None = None,
    scopes: frozenset[str] = frozenset({"agent:update", "secret:update"}),
) -> Role:
    return Role(
        type="user",
        user_id=str(uuid.uuid4()),
        service_id="tracecat-api",
        workspace_id=workspace_id or uuid.uuid4(),
        organization_id=organization_id or uuid.uuid4(),
        scopes=scopes,
    )


def _mock_session_with_rows(*rows: Any) -> AsyncMock:
    session = AsyncMock()
    results = []
    for row in rows:
        result = MagicMock()
        tuples_mock = MagicMock()
        tuples_mock.one_or_none.return_value = row
        result.tuples.return_value = tuples_mock
        result.scalar_one_or_none.return_value = row
        results.append(result)
    session.execute = AsyncMock(side_effect=results if results else [MagicMock()])
    return session


@pytest.mark.anyio
async def test_get_slack_udf_bot_auth_returns_empty_when_unconfigured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    role = _make_role()
    monkeypatch.setattr(udf_auth, "is_org_entitled", AsyncMock(return_value=True))
    session = _mock_session_with_rows(None)

    result = await get_slack_udf_bot_auth(session, role)

    assert result == SlackChannelBotUdfAuthRead()
    assert result.bot_id is None
    assert result.is_active is False


@pytest.mark.anyio
async def test_get_slack_udf_bot_auth_returns_empty_when_not_entitled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    role = _make_role()
    monkeypatch.setattr(udf_auth, "is_org_entitled", AsyncMock(return_value=False))
    session = AsyncMock()

    result = await get_slack_udf_bot_auth(session, role)

    assert result == SlackChannelBotUdfAuthRead()
    session.execute.assert_not_awaited()


@pytest.mark.anyio
async def test_get_slack_udf_bot_auth_returns_active_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = Fernet.generate_key().decode()
    monkeypatch.setattr(udf_auth, "get_db_encryption_key", lambda: key)
    monkeypatch.setattr(udf_auth, "is_org_entitled", AsyncMock(return_value=True))

    role = _make_role()
    bot_id = uuid.uuid4()
    preset_id = uuid.uuid4()
    encrypted = encrypt_value(
        orjson.dumps({"bot_token": "xoxb-test-token"}),
        key=key,
    )
    row = (
        bot_id,
        bot_id,
        role.workspace_id,
        ChannelBotProvider.SLACK.value,
        ChannelBotAppOwner.PLATFORM.value,
        ChannelBotStatus.ACTIVE.value,
        preset_id,
        "T12345",
        encrypted,
        "SOC Triage Agent",
    )
    session = _mock_session_with_rows(row)

    result = await get_slack_udf_bot_auth(session, role)

    assert result.bot_id == bot_id
    assert result.app_owner == ChannelBotAppOwner.PLATFORM
    assert result.status == ChannelBotStatus.ACTIVE
    assert result.is_active is True
    assert result.agent_preset_id == preset_id
    assert result.agent_name == "SOC Triage Agent"
    assert result.provider_tenant_id == "T12345"


@pytest.mark.anyio
async def test_get_slack_udf_bot_auth_marks_inactive_when_paused_or_corrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = Fernet.generate_key().decode()
    monkeypatch.setattr(udf_auth, "get_db_encryption_key", lambda: key)
    monkeypatch.setattr(udf_auth, "is_org_entitled", AsyncMock(return_value=True))

    role = _make_role()
    bot_id = uuid.uuid4()
    preset_id = uuid.uuid4()
    row = (
        bot_id,
        bot_id,
        role.workspace_id,
        ChannelBotProvider.SLACK.value,
        ChannelBotAppOwner.WORKSPACE.value,
        ChannelBotStatus.PAUSED.value,
        preset_id,
        "T12345",
        b"not-valid-fernet",
        "Custom Bot",
    )
    session = _mock_session_with_rows(row)

    result = await get_slack_udf_bot_auth(session, role)

    assert result.bot_id == bot_id
    assert result.status == ChannelBotStatus.PAUSED
    assert result.is_active is False


@pytest.mark.anyio
async def test_set_slack_udf_bot_auth_selects_active_slack_bot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = Fernet.generate_key().decode()
    monkeypatch.setattr(udf_auth, "get_db_encryption_key", lambda: key)
    monkeypatch.setattr(udf_auth, "is_org_entitled", AsyncMock(return_value=True))

    role = _make_role()
    bot_id = uuid.uuid4()
    preset_id = uuid.uuid4()
    encrypted = encrypt_value(
        orjson.dumps({"bot_token": "xoxb-selected-token"}),
        key=key,
    )
    workspace = SimpleNamespace(id=role.workspace_id, slack_udf_channel_bot_id=None)
    bot = SimpleNamespace(
        id=bot_id,
        workspace_id=role.workspace_id,
        provider=ChannelBotProvider.SLACK.value,
        app_owner=ChannelBotAppOwner.PLATFORM.value,
        status=ChannelBotStatus.ACTIVE.value,
        agent_preset_id=preset_id,
        provider_tenant_id="T99999",
        encrypted_credentials=encrypted,
    )
    get_row = (
        bot_id,
        bot_id,
        role.workspace_id,
        ChannelBotProvider.SLACK.value,
        ChannelBotAppOwner.PLATFORM.value,
        ChannelBotStatus.ACTIVE.value,
        preset_id,
        "T99999",
        encrypted,
        "Default Agent",
    )
    session = _mock_session_with_rows(get_row)
    session.scalar = AsyncMock(side_effect=[workspace, bot])
    session.flush = AsyncMock()

    result = await set_slack_udf_bot_auth(session, role, bot_id)

    assert workspace.slack_udf_channel_bot_id == bot_id
    assert result.bot_id == bot_id
    assert result.is_active is True
    assert result.agent_name == "Default Agent"
    session.flush.assert_awaited_once()


@pytest.mark.anyio
async def test_set_slack_udf_bot_auth_clears_when_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(udf_auth, "is_org_entitled", AsyncMock(return_value=True))
    role = _make_role()
    workspace = SimpleNamespace(
        id=role.workspace_id, slack_udf_channel_bot_id=uuid.uuid4()
    )
    session = _mock_session_with_rows(None)
    session.scalar = AsyncMock(return_value=workspace)
    session.flush = AsyncMock()

    result = await set_slack_udf_bot_auth(session, role, None)

    assert workspace.slack_udf_channel_bot_id is None
    assert result == SlackChannelBotUdfAuthRead()
    session.flush.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("bot_obj", "exc_type", "match"),
    [
        (None, TracecatNotFoundError, "Slack channel bot not found"),
        (
            SimpleNamespace(
                id=uuid.uuid4(),
                provider="teams",
                status=ChannelBotStatus.ACTIVE.value,
                encrypted_credentials=b"x",
            ),
            TracecatValidationError,
            "Only Slack channel bots",
        ),
        (
            SimpleNamespace(
                id=uuid.uuid4(),
                provider=ChannelBotProvider.SLACK.value,
                status=ChannelBotStatus.PAUSED.value,
                encrypted_credentials=b"x",
            ),
            TracecatValidationError,
            "must be active",
        ),
        (
            SimpleNamespace(
                id=uuid.uuid4(),
                provider=ChannelBotProvider.SLACK.value,
                status=ChannelBotStatus.ACTIVE.value,
                encrypted_credentials=b"corrupt",
            ),
            TracecatValidationError,
            "readable bot token",
        ),
    ],
)
async def test_set_slack_udf_bot_auth_rejects_invalid_bots(
    monkeypatch: pytest.MonkeyPatch,
    bot_obj: Any,
    exc_type: type[Exception],
    match: str,
) -> None:
    key = Fernet.generate_key().decode()
    monkeypatch.setattr(udf_auth, "get_db_encryption_key", lambda: key)
    role = _make_role()
    workspace = SimpleNamespace(id=role.workspace_id, slack_udf_channel_bot_id=None)
    session = AsyncMock()
    session.scalar = AsyncMock(side_effect=[workspace, bot_obj])

    with pytest.raises(exc_type, match=match):
        await set_slack_udf_bot_auth(session, role, uuid.uuid4())


@pytest.mark.anyio
async def test_clear_slack_udf_bot_auth_if_matches_executes_update() -> None:
    session = AsyncMock()
    await clear_slack_udf_bot_auth_if_matches(session, uuid.uuid4(), uuid.uuid4())
    session.execute.assert_awaited_once()


@pytest.mark.anyio
async def test_resolve_slack_channel_bot_token_returns_token_and_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = Fernet.generate_key().decode()
    monkeypatch.setattr(udf_auth, "get_db_encryption_key", lambda: key)
    monkeypatch.setattr(udf_auth, "is_org_entitled", AsyncMock(return_value=True))

    bot_id = uuid.uuid4()
    expires_ts = 1_800_000_000
    encrypted = encrypt_value(
        orjson.dumps(
            {
                "bot_token": "xoxb-resolved",
                "bot_token_expires_at": expires_ts,
            }
        ),
        key=key,
    )
    session = _mock_session_with_rows((bot_id, encrypted))

    @asynccontextmanager
    async def _fake_session_cm():
        yield session

    monkeypatch.setattr(udf_auth, "get_async_session_context_manager", _fake_session_cm)

    token = await resolve_slack_channel_bot_token(_make_role())

    assert token == SlackUdfBotToken(
        bot_token="xoxb-resolved",
        expires_at=datetime.fromtimestamp(expires_ts, tz=UTC),
    )


@pytest.mark.anyio
async def test_resolve_action_secrets_channel_bot_precedence_in_default_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expires = datetime(2027, 1, 1, tzinfo=UTC)
    bot_token = SlackUdfBotToken(bot_token="xoxb-channel-bot", expires_at=expires)
    resolver_mock = AsyncMock(return_value=bot_token)
    monkeypatch.setattr(
        secrets_manager, "resolve_slack_channel_bot_token", resolver_mock
    )

    sandbox_calls: list[dict[str, Any]] = []

    class _FakeAuthSandbox:
        def __init__(
            self,
            secrets: set[str],
            environment: str,
            optional_secrets: set[str],
        ) -> None:
            sandbox_calls.append(
                {
                    "secrets": secrets,
                    "environment": environment,
                    "optional_secrets": optional_secrets,
                }
            )
            self.secrets = (
                {
                    "slack": {
                        "SLACK_BOT_TOKEN": "xoxb-manual-secret",
                        "EXTRA_KEY": "keep-me",
                    }
                }
                if "slack" in secrets
                else {}
            )

        async def __aenter__(self) -> _FakeAuthSandbox:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

    monkeypatch.setattr(secrets_manager, "AuthSandbox", _FakeAuthSandbox)
    monkeypatch.setattr(
        secrets_manager, "_inject_runtime_aws_external_id", lambda _s: None
    )

    token = ctx_role.set(_make_role())
    try:
        # When only SLACK_BOT_TOKEN is needed, AuthSandbox skips loading the
        # stored `slack` secret entirely so disabled fallback stores cannot fail it.
        resolved = await secrets_manager.resolve_action_secrets(
            secret_exprs=set(),
            action_secrets={RegistrySecret(name="slack", keys=["SLACK_BOT_TOKEN"])},
            environment=DEFAULT_SECRETS_ENVIRONMENT,
        )
        # When another key of `slack` is also requested, AuthSandbox still loads
        # `slack` optionally and channel-bot auth overrides SLACK_BOT_TOKEN.
        resolved_with_extra = await secrets_manager.resolve_action_secrets(
            secret_exprs=set(),
            action_secrets={
                RegistrySecret(name="slack", keys=["SLACK_BOT_TOKEN", "EXTRA_KEY"])
            },
            environment=DEFAULT_SECRETS_ENVIRONMENT,
        )
    finally:
        ctx_role.reset(token)

    assert resolver_mock.await_count == 2
    assert sandbox_calls[0]["secrets"] == set()
    assert resolved.values["slack"] == {"SLACK_BOT_TOKEN": "xoxb-channel-bot"}
    assert resolved.expires_at == expires

    assert sandbox_calls[1]["secrets"] == {"slack"}
    assert sandbox_calls[1]["optional_secrets"] == {"slack"}
    assert resolved_with_extra.values["slack"]["SLACK_BOT_TOKEN"] == "xoxb-channel-bot"
    assert resolved_with_extra.values["slack"]["EXTRA_KEY"] == "keep-me"
    assert resolved_with_extra.expires_at == expires


@pytest.mark.anyio
async def test_set_slack_udf_bot_auth_enforces_scopes_before_db() -> None:
    session = AsyncMock()
    role = _make_role(scopes=frozenset({"agent:read", "secret:read"}))

    with pytest.raises(ScopeDeniedError):
        await set_slack_udf_bot_auth(session, role, uuid.uuid4())

    session.scalar.assert_not_awaited()


@pytest.mark.anyio
async def test_validate_single_secret_accepts_slack_channel_bot_in_default_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        validation_service,
        "get_slack_udf_bot_auth",
        AsyncMock(
            return_value=SlackChannelBotUdfAuthRead(
                bot_id=uuid.uuid4(),
                is_active=True,
            )
        ),
    )
    monkeypatch.setattr(
        "tracecat.secrets.service.get_db_encryption_key",
        lambda: Fernet.generate_key().decode(),
    )
    secrets_service = SecretsService(AsyncMock(), role=_make_role())
    get_secret_mock = AsyncMock(side_effect=TracecatNotFoundError("not found"))
    monkeypatch.setattr(
        secrets_service,
        "get_secret_by_name",
        get_secret_mock,
    )

    # Default env with only SLACK_BOT_TOKEN required passes without reading the manual secret.
    results = await validation_service.validate_single_secret(
        secrets_service=secrets_service,
        checked_keys=set(),
        environment=DEFAULT_SECRETS_ENVIRONMENT,
        registry_secret=RegistrySecret(name="slack", keys=["SLACK_BOT_TOKEN"]),
    )
    assert results == []
    get_secret_mock.assert_not_awaited()

    # Default env requesting another required key still reports that key missing.
    extra_results = await validation_service.validate_single_secret(
        secrets_service=secrets_service,
        checked_keys=set(),
        environment=DEFAULT_SECRETS_ENVIRONMENT,
        registry_secret=RegistrySecret(
            name="slack", keys=["SLACK_BOT_TOKEN", "EXTRA_KEY"]
        ),
    )
    assert len(extra_results) == 1
    assert "EXTRA_KEY" in extra_results[0].msg

    # Non-default env still requires a manual secret.
    staging_results = await validation_service.validate_single_secret(
        secrets_service=secrets_service,
        checked_keys=set(),
        environment="staging",
        registry_secret=RegistrySecret(name="slack", keys=["SLACK_BOT_TOKEN"]),
    )
    assert len(staging_results) == 1
    assert "missing in the secrets manager" in staging_results[0].msg


@pytest.mark.anyio
async def test_resolve_action_secrets_skips_channel_bot_in_non_default_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolver_mock = AsyncMock(
        return_value=SlackUdfBotToken(bot_token="xoxb-channel-bot", expires_at=None)
    )
    monkeypatch.setattr(
        secrets_manager, "resolve_slack_channel_bot_token", resolver_mock
    )

    class _FakeAuthSandbox:
        def __init__(self, **_kwargs: Any) -> None:
            self.secrets = {"slack": {"SLACK_BOT_TOKEN": "xoxb-staging-secret"}}

        async def __aenter__(self) -> _FakeAuthSandbox:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

    monkeypatch.setattr(secrets_manager, "AuthSandbox", _FakeAuthSandbox)
    monkeypatch.setattr(
        secrets_manager, "_inject_runtime_aws_external_id", lambda _s: None
    )

    token = ctx_role.set(_make_role())
    try:
        resolved = await secrets_manager.resolve_action_secrets(
            secret_exprs=set(),
            action_secrets={RegistrySecret(name="slack", keys=["SLACK_BOT_TOKEN"])},
            environment="staging",
        )
    finally:
        ctx_role.reset(token)

    resolver_mock.assert_not_awaited()
    assert resolved.values["slack"]["SLACK_BOT_TOKEN"] == "xoxb-staging-secret"
