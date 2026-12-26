from __future__ import annotations

import base64
import hashlib
import hmac
import json
import uuid
from datetime import UTC, datetime

import pytest
from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config
from tracecat.agent.channels.legacy import service as channel_service_module
from tracecat.agent.channels.legacy.schemas import (
    AgentChannelTokenCreate,
    AgentChannelTokenUpdate,
    ChannelType,
    SlackChannelTokenConfig,
)
from tracecat.agent.channels.legacy.service import (
    ENCRYPTED_CONFIG_VALUE_PREFIX,
    PENDING_SLACK_BOT_TOKEN,
    REDACTED_SLACK_SECRET,
    REDACTED_SLACK_SIGNING_SECRET_PREFIX,
    SLACK_OAUTH_STATE_TTL_SECONDS,
    AgentChannelService,
)
from tracecat.auth.types import Role
from tracecat.db.models import AgentPreset, OrganizationTier, Tier, Workspace
from tracecat.exceptions import (
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.tiers.enums import Entitlement

pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture(autouse=True)
def set_db_encryption_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        channel_service_module.config,
        "TRACECAT__DB_ENCRYPTION_KEY",
        Fernet.generate_key().decode(),
    )
    monkeypatch.setattr(config, "TRACECAT__SIGNING_SECRET", "test-signing-secret")


@pytest.fixture
async def agent_channel_service(
    session: AsyncSession, svc_role: Role
) -> AgentChannelService:
    return AgentChannelService(session=session, role=svc_role)


@pytest.fixture
async def agent_preset(session: AsyncSession, svc_workspace: Workspace) -> AgentPreset:
    preset = AgentPreset(
        workspace_id=svc_workspace.id,
        name="Slack Agent",
        slug=f"slack-agent-{uuid.uuid4().hex[:8]}",
        model_name="gpt-4o-mini",
        model_provider="openai",
    )
    session.add(preset)
    await session.commit()
    await session.refresh(preset)
    return preset


@pytest.mark.anyio
async def test_to_read_redacts_slack_secrets(
    agent_channel_service: AgentChannelService,
    agent_preset: AgentPreset,
) -> None:
    token = await agent_channel_service.create_token(
        AgentChannelTokenCreate(
            agent_preset_id=agent_preset.id,
            channel_type=ChannelType.SLACK,
            config=SlackChannelTokenConfig(
                slack_bot_token="xoxb-real-secret",
                slack_client_id="12345.67890",
                slack_client_secret="client-secret",
                slack_signing_secret="signing-secret",
            ),
            is_active=False,
        )
    )

    read_token = agent_channel_service.to_read(token)

    assert read_token.config.slack_bot_token == REDACTED_SLACK_SECRET
    assert read_token.config.slack_client_id == "12345.67890"
    assert read_token.config.slack_client_secret is None
    assert (
        read_token.config.slack_signing_secret
        == f"{REDACTED_SLACK_SIGNING_SECRET_PREFIX}redacted"
    )


@pytest.mark.anyio
async def test_to_read_preserves_pending_bot_token_placeholder(
    agent_channel_service: AgentChannelService,
    agent_preset: AgentPreset,
) -> None:
    token = await agent_channel_service.create_token(
        AgentChannelTokenCreate(
            agent_preset_id=agent_preset.id,
            channel_type=ChannelType.SLACK,
            config=SlackChannelTokenConfig(
                slack_bot_token=PENDING_SLACK_BOT_TOKEN,
                slack_client_id="12345.67890",
                slack_client_secret="client-secret",
                slack_signing_secret="__tracecat_pending_signing_secret__placeholder",
            ),
            is_active=False,
        )
    )

    read_token = agent_channel_service.to_read(token)

    assert read_token.config.slack_bot_token == PENDING_SLACK_BOT_TOKEN
    assert (
        read_token.config.slack_signing_secret
        == f"{REDACTED_SLACK_SIGNING_SECRET_PREFIX}redacted"
    )


@pytest.mark.anyio
async def test_to_read_redacts_prefix_colliding_slack_signing_secret(
    agent_channel_service: AgentChannelService,
    agent_preset: AgentPreset,
) -> None:
    token = await agent_channel_service.create_token(
        AgentChannelTokenCreate(
            agent_preset_id=agent_preset.id,
            channel_type=ChannelType.SLACK,
            config=SlackChannelTokenConfig(
                slack_bot_token="xoxb-real-secret",
                slack_client_id="12345.67890",
                slack_client_secret="client-secret",
                slack_signing_secret=(
                    f"{REDACTED_SLACK_SIGNING_SECRET_PREFIX}looks-like-real"
                ),
            ),
            is_active=False,
        )
    )

    read_token = agent_channel_service.to_read(token)

    assert (
        read_token.config.slack_signing_secret
        == f"{REDACTED_SLACK_SIGNING_SECRET_PREFIX}redacted"
    )


@pytest.mark.anyio
async def test_update_token_rejects_null_is_active(
    agent_channel_service: AgentChannelService,
    agent_preset: AgentPreset,
) -> None:
    token = await agent_channel_service.create_token(
        AgentChannelTokenCreate(
            agent_preset_id=agent_preset.id,
            channel_type=ChannelType.SLACK,
            config=SlackChannelTokenConfig(
                slack_bot_token="xoxb-real-secret",
                slack_client_id="12345.67890",
                slack_client_secret="client-secret",
                slack_signing_secret="signing-secret",
            ),
            is_active=True,
        )
    )

    with pytest.raises(TracecatValidationError, match="is_active cannot be null"):
        await agent_channel_service.update_token(
            token,
            AgentChannelTokenUpdate(is_active=None),
        )


@pytest.mark.anyio
async def test_create_token_rejects_soft_deleted_preset(
    agent_channel_service: AgentChannelService,
    agent_preset: AgentPreset,
) -> None:
    """Channel tokens cannot be created for soft-deleted presets."""
    agent_preset.deleted_at = datetime.now(UTC)
    agent_channel_service.session.add(agent_preset)
    await agent_channel_service.session.commit()

    with pytest.raises(TracecatNotFoundError, match="not found in workspace"):
        await agent_channel_service.create_token(
            AgentChannelTokenCreate(
                agent_preset_id=agent_preset.id,
                channel_type=ChannelType.SLACK,
                config=SlackChannelTokenConfig(
                    slack_bot_token="xoxb-real-secret",
                    slack_client_id="12345.67890",
                    slack_client_secret="client-secret",
                    slack_signing_secret="signing-secret",
                ),
                is_active=True,
            )
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("bot_token", "is_active"),
    [("xoxb-real-secret", True), (PENDING_SLACK_BOT_TOKEN, False)],
    ids=["active", "pending"],
)
async def test_create_token_locks_preset(
    agent_channel_service: AgentChannelService,
    agent_preset: AgentPreset,
    monkeypatch: pytest.MonkeyPatch,
    bot_token: str,
    is_active: bool,
) -> None:
    """Creating an active or pending token locks the preset before insertion."""
    captured_locks: list[bool] = []
    original_require_workspace_preset = agent_channel_service._require_workspace_preset

    async def instrumented_require_workspace_preset(
        preset_id: uuid.UUID, *, lock: bool = False
    ) -> None:
        captured_locks.append(lock)
        await original_require_workspace_preset(preset_id, lock=lock)

    monkeypatch.setattr(
        agent_channel_service,
        "_require_workspace_preset",
        instrumented_require_workspace_preset,
    )

    await agent_channel_service.create_token(
        AgentChannelTokenCreate(
            agent_preset_id=agent_preset.id,
            channel_type=ChannelType.SLACK,
            config=SlackChannelTokenConfig(
                slack_bot_token=bot_token,
                slack_client_id="12345.67890",
                slack_client_secret="client-secret",
                slack_signing_secret="signing-secret",
            ),
            is_active=is_active,
        )
    )

    assert captured_locks == [True]


@pytest.mark.anyio
async def test_update_token_rejects_reactivating_soft_deleted_preset(
    agent_channel_service: AgentChannelService,
    agent_preset: AgentPreset,
) -> None:
    """Soft-deleted presets cannot have inactive tokens reactivated."""
    token = await agent_channel_service.create_token(
        AgentChannelTokenCreate(
            agent_preset_id=agent_preset.id,
            channel_type=ChannelType.SLACK,
            config=SlackChannelTokenConfig(
                slack_bot_token="xoxb-real-secret",
                slack_client_id="12345.67890",
                slack_client_secret="client-secret",
                slack_signing_secret="signing-secret",
            ),
            is_active=False,
        )
    )
    agent_preset.deleted_at = datetime.now(UTC)
    agent_channel_service.session.add(agent_preset)
    await agent_channel_service.session.commit()

    with pytest.raises(TracecatNotFoundError, match="not found in workspace"):
        await agent_channel_service.update_token(
            token,
            AgentChannelTokenUpdate(is_active=True),
        )


@pytest.mark.anyio
async def test_update_token_rejects_config_update_for_soft_deleted_preset(
    agent_channel_service: AgentChannelService,
    agent_preset: AgentPreset,
) -> None:
    """Soft-deleted presets cannot receive channel config updates."""
    token = await agent_channel_service.create_token(
        AgentChannelTokenCreate(
            agent_preset_id=agent_preset.id,
            channel_type=ChannelType.SLACK,
            config=SlackChannelTokenConfig(
                slack_bot_token=PENDING_SLACK_BOT_TOKEN,
                slack_client_id="12345.67890",
                slack_client_secret="client-secret",
                slack_signing_secret="signing-secret",
            ),
            is_active=False,
        )
    )
    agent_preset.deleted_at = datetime.now(UTC)
    agent_channel_service.session.add(agent_preset)
    await agent_channel_service.session.commit()

    with pytest.raises(TracecatNotFoundError, match="not found in workspace"):
        await agent_channel_service.update_token(
            token,
            AgentChannelTokenUpdate(
                config=SlackChannelTokenConfig(
                    slack_bot_token=PENDING_SLACK_BOT_TOKEN,
                    slack_client_id="updated-client-id",
                    slack_client_secret="updated-client-secret",
                    slack_signing_secret="updated-signing-secret",
                ),
                is_active=False,
            ),
        )


@pytest.mark.anyio
async def test_update_token_locks_preset_when_reactivating(
    agent_channel_service: AgentChannelService,
    agent_preset: AgentPreset,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reactivating a token locks the preset before mutation."""
    token = await agent_channel_service.create_token(
        AgentChannelTokenCreate(
            agent_preset_id=agent_preset.id,
            channel_type=ChannelType.SLACK,
            config=SlackChannelTokenConfig(
                slack_bot_token="xoxb-real-secret",
                slack_client_id="12345.67890",
                slack_client_secret="client-secret",
                slack_signing_secret="signing-secret",
            ),
            is_active=False,
        )
    )
    captured_locks: list[bool] = []
    original_require_workspace_preset = agent_channel_service._require_workspace_preset

    async def instrumented_require_workspace_preset(
        preset_id: uuid.UUID, *, lock: bool = False
    ) -> None:
        captured_locks.append(lock)
        await original_require_workspace_preset(preset_id, lock=lock)

    monkeypatch.setattr(
        agent_channel_service,
        "_require_workspace_preset",
        instrumented_require_workspace_preset,
    )

    await agent_channel_service.update_token(
        token,
        AgentChannelTokenUpdate(is_active=True),
    )

    assert captured_locks == [True]


@pytest.mark.anyio
async def test_public_token_lookup_rejects_soft_deleted_preset(
    agent_channel_service: AgentChannelService,
    agent_preset: AgentPreset,
) -> None:
    """Public token lookup ignores tokens attached to soft-deleted presets."""
    token = await agent_channel_service.create_token(
        AgentChannelTokenCreate(
            agent_preset_id=agent_preset.id,
            channel_type=ChannelType.SLACK,
            config=SlackChannelTokenConfig(
                slack_bot_token="xoxb-real-secret",
                slack_client_id="12345.67890",
                slack_client_secret="client-secret",
                slack_signing_secret="signing-secret",
            ),
            is_active=True,
        )
    )
    agent_preset.deleted_at = datetime.now(UTC)
    agent_channel_service.session.add(agent_preset)
    await agent_channel_service.session.commit()

    token_record = await AgentChannelService.get_token_for_public_request(
        agent_channel_service.session,
        token_id=token.id,
        channel_type=ChannelType.SLACK,
    )

    assert token_record is None


@pytest.mark.anyio
async def test_create_token_encrypts_sensitive_slack_config_at_rest(
    agent_channel_service: AgentChannelService,
    agent_preset: AgentPreset,
) -> None:
    token = await agent_channel_service.create_token(
        AgentChannelTokenCreate(
            agent_preset_id=agent_preset.id,
            channel_type=ChannelType.SLACK,
            config=SlackChannelTokenConfig(
                slack_bot_token="xoxb-real-secret",
                slack_client_id="12345.67890",
                slack_client_secret="client-secret",
                slack_signing_secret="signing-secret",
            ),
            is_active=False,
        )
    )

    assert token.config["slack_bot_token"].startswith(ENCRYPTED_CONFIG_VALUE_PREFIX)
    assert token.config["slack_client_secret"].startswith(ENCRYPTED_CONFIG_VALUE_PREFIX)
    assert token.config["slack_signing_secret"].startswith(
        ENCRYPTED_CONFIG_VALUE_PREFIX
    )
    assert token.config["slack_client_id"] == "12345.67890"


@pytest.mark.anyio
async def test_update_token_rejects_pending_bot_token_when_token_remains_active(
    agent_channel_service: AgentChannelService,
    agent_preset: AgentPreset,
) -> None:
    token = await agent_channel_service.create_token(
        AgentChannelTokenCreate(
            agent_preset_id=agent_preset.id,
            channel_type=ChannelType.SLACK,
            config=SlackChannelTokenConfig(
                slack_bot_token="xoxb-real-secret",
                slack_client_id="12345.67890",
                slack_client_secret="client-secret",
                slack_signing_secret="signing-secret",
            ),
            is_active=True,
        )
    )

    with pytest.raises(
        TracecatValidationError,
        match="Cannot activate token without Slack bot token",
    ):
        await agent_channel_service.update_token(
            token,
            AgentChannelTokenUpdate(
                config=SlackChannelTokenConfig(
                    slack_bot_token=PENDING_SLACK_BOT_TOKEN,
                    slack_client_id="12345.67890",
                    slack_client_secret="client-secret",
                    slack_signing_secret="signing-secret",
                )
            ),
        )


def _slack_create_params(preset_id: uuid.UUID) -> AgentChannelTokenCreate:
    return AgentChannelTokenCreate(
        agent_preset_id=preset_id,
        channel_type=ChannelType.SLACK,
        config=SlackChannelTokenConfig(
            slack_bot_token="xoxb-real-secret",
            slack_signing_secret="signing-secret",
        ),
        is_active=True,
    )


async def _enable_agent_channels_preview(
    service: AgentChannelService, monkeypatch: pytest.MonkeyPatch
) -> AgentChannelService:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", True)
    tier = Tier(
        display_name=f"Preview {uuid.uuid4().hex[:8]}",
        entitlements={Entitlement.AGENT_CHANNELS_PREVIEW.value: True},
        is_default=False,
        sort_order=0,
        is_active=True,
    )
    service.session.add(tier)
    await service.session.flush()
    service.session.add(
        OrganizationTier(organization_id=service.organization_id, tier_id=tier.id)
    )
    await service.session.commit()
    return AgentChannelService(session=service.session, role=service.role)


@pytest.mark.anyio
async def test_create_token_refused_when_agent_channels_preview_enabled(
    agent_channel_service: AgentChannelService,
    agent_preset: AgentPreset,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    preview_service = await _enable_agent_channels_preview(
        agent_channel_service, monkeypatch
    )

    with pytest.raises(TracecatConflictError):
        await preview_service.create_token(_slack_create_params(agent_preset.id))


@pytest.mark.anyio
async def test_update_token_refuses_config_when_agent_channels_preview_enabled(
    agent_channel_service: AgentChannelService,
    agent_preset: AgentPreset,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = await agent_channel_service.create_token(
        _slack_create_params(agent_preset.id)
    )
    preview_service = await _enable_agent_channels_preview(
        agent_channel_service, monkeypatch
    )

    with pytest.raises(TracecatConflictError):
        await preview_service.update_token(
            token,
            AgentChannelTokenUpdate(
                config=SlackChannelTokenConfig(
                    slack_bot_token="xoxb-updated-secret",
                    slack_signing_secret="updated-signing-secret",
                )
            ),
        )


@pytest.mark.anyio
async def test_update_token_allows_is_active_only_when_agent_channels_preview_enabled(
    agent_channel_service: AgentChannelService,
    agent_preset: AgentPreset,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = await agent_channel_service.create_token(
        _slack_create_params(agent_preset.id)
    )
    preview_service = await _enable_agent_channels_preview(
        agent_channel_service, monkeypatch
    )

    deactivated = await preview_service.update_token(
        token, AgentChannelTokenUpdate(is_active=False)
    )
    assert deactivated.is_active is False

    reactivated = await preview_service.update_token(
        deactivated, AgentChannelTokenUpdate(is_active=True)
    )
    assert reactivated.is_active is True


def _set_signing_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "TRACECAT__SIGNING_SECRET", "test-signing-secret")


def _build_legacy_state(
    *,
    token_id: uuid.UUID,
    workspace_id: uuid.UUID,
    return_url: str,
    exp: int,
    signing_secret: str,
) -> str:
    payload_json = json.dumps(
        {
            "token_id": str(token_id),
            "workspace_id": str(workspace_id),
            "return_url": return_url,
            "exp": exp,
        },
        separators=(",", ":"),
    )
    payload_b64 = base64.urlsafe_b64encode(payload_json.encode()).decode().rstrip("=")
    signature = hmac.new(
        signing_secret.encode(),
        payload_b64.encode(),
        hashlib.sha256,
    ).hexdigest()
    return f"{payload_b64}.{signature}"


def _b64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def _b64url_decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def test_create_and_parse_slack_oauth_state_v2(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_signing_secret(monkeypatch)
    monkeypatch.setattr(
        "tracecat.agent.channels.legacy.service.time.time", lambda: 1_000_000
    )

    token_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    return_url = "https://app.example.com/workspaces/abc/agents/def?builderPrompt=test"
    state = AgentChannelService.create_slack_oauth_state(
        token_id=token_id,
        workspace_id=workspace_id,
        return_url=return_url,
    )

    assert state.startswith("v2.")
    assert str(token_id) not in state
    payload = AgentChannelService.parse_slack_oauth_state(state)
    assert payload == {
        "token_id": str(token_id),
        "workspace_id": str(workspace_id),
        "return_url": return_url,
    }


def test_parse_slack_oauth_state_v2_rejects_tampering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_signing_secret(monkeypatch)
    monkeypatch.setattr(
        "tracecat.agent.channels.legacy.service.time.time", lambda: 1_000_000
    )

    state = AgentChannelService.create_slack_oauth_state(
        token_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        return_url="https://app.example.com/workspaces/abc/agents/def",
    )
    version, nonce_b64, ciphertext_b64 = state.split(".")
    ciphertext = bytearray(_b64url_decode(ciphertext_b64))
    ciphertext[0] ^= 0x01
    tampered_state = f"{version}.{nonce_b64}.{_b64url_encode(bytes(ciphertext))}"

    with pytest.raises(TracecatValidationError, match="Invalid OAuth state"):
        AgentChannelService.parse_slack_oauth_state(tampered_state)


def test_parse_slack_oauth_state_v2_rejects_expired_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_signing_secret(monkeypatch)
    monkeypatch.setattr(
        "tracecat.agent.channels.legacy.service.time.time", lambda: 1_000_000
    )
    state = AgentChannelService.create_slack_oauth_state(
        token_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        return_url="https://app.example.com/workspaces/abc/agents/def",
    )
    monkeypatch.setattr(
        "tracecat.agent.channels.legacy.service.time.time",
        lambda: 1_000_000 + SLACK_OAUTH_STATE_TTL_SECONDS + 1,
    )

    with pytest.raises(TracecatValidationError, match="OAuth state expired"):
        AgentChannelService.parse_slack_oauth_state(state)


def test_parse_slack_oauth_state_accepts_legacy_signed_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    signing_secret = "test-signing-secret"
    monkeypatch.setattr(config, "TRACECAT__SIGNING_SECRET", signing_secret)
    monkeypatch.setattr(
        "tracecat.agent.channels.legacy.service.time.time", lambda: 1_000_000
    )

    token_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    return_url = "https://app.example.com/workspaces/abc/agents/def"
    legacy_state = _build_legacy_state(
        token_id=token_id,
        workspace_id=workspace_id,
        return_url=return_url,
        exp=1_000_000 + SLACK_OAUTH_STATE_TTL_SECONDS,
        signing_secret=signing_secret,
    )

    payload = AgentChannelService.parse_slack_oauth_state(legacy_state)
    assert payload == {
        "token_id": str(token_id),
        "workspace_id": str(workspace_id),
        "return_url": return_url,
    }
