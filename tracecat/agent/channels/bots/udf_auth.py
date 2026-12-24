"""Workspace-level Slack channel bot selection for default-env Slack UDF auth."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

import orjson
from cryptography.fernet import InvalidToken
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.channels.bots.schemas import ChannelBotAppOwner, ChannelBotStatus
from tracecat.agent.channels.enums import ChannelBotProvider
from tracecat.auth.secrets import get_db_encryption_key
from tracecat.auth.types import Role
from tracecat.authz.controls import check_scopes
from tracecat.db.engine import get_async_session_context_manager
from tracecat.db.models import AgentChannelBot, AgentPreset, Workspace
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.logger import logger
from tracecat.secrets.encryption import decrypt_value
from tracecat.tiers.access import is_org_entitled
from tracecat.tiers.enums import Entitlement


@dataclass(frozen=True, slots=True)
class SlackUdfBotToken:
    """Decrypted Slack channel bot token and optional expiry for UDF execution."""

    bot_token: str
    expires_at: datetime | None


class SlackChannelBotUdfAuthRead(BaseModel):
    """Workspace Slack channel bot UDF authentication status (metadata only)."""

    bot_id: uuid.UUID | None = Field(
        default=None,
        description="Selected Slack channel bot ID, or null when disabled.",
    )
    app_owner: ChannelBotAppOwner | None = Field(
        default=None,
        description="Whether the selected bot is the platform app or a custom workspace app.",
    )
    status: ChannelBotStatus | None = Field(
        default=None,
        description="Current status of the selected Slack channel bot.",
    )
    is_active: bool = Field(
        default=False,
        description="True when the selected bot is active and has a readable bot token.",
    )
    agent_preset_id: uuid.UUID | None = Field(
        default=None,
        description="Default agent preset ID associated with the selected bot.",
    )
    agent_name: str | None = Field(
        default=None,
        description="Name of the default agent preset associated with the selected bot.",
    )
    provider_tenant_id: str | None = Field(
        default=None,
        description="Slack workspace/team ID where the selected bot is installed.",
    )


class SlackChannelBotUdfAuthUpdate(BaseModel):
    """Request payload to select or clear the workspace's Slack UDF channel bot."""

    model_config = ConfigDict(extra="forbid")

    bot_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "Active Slack channel bot ID to use for default-environment Slack UDFs, "
            "or null to disable and fall back to the workspace `slack` secret."
        ),
    )


def _read_slack_bot_token(
    encrypted_credentials: bytes, bot_id: uuid.UUID
) -> SlackUdfBotToken | None:
    """Decrypt and extract ``bot_token`` and optional expiry from a Slack channel bot."""
    key = get_db_encryption_key()
    try:
        plaintext = decrypt_value(encrypted_credentials, key=key)
    except (InvalidToken, ValueError):
        logger.error(
            "Failed to decrypt Slack channel bot credentials for UDF auth",
            bot_id=str(bot_id),
        )
        return None

    try:
        payload = orjson.loads(plaintext)
    except orjson.JSONDecodeError:
        logger.error(
            "Slack channel bot credentials are not valid JSON",
            bot_id=str(bot_id),
        )
        return None

    if not isinstance(payload, dict):
        return None

    bot_token = payload.get("bot_token")
    if not isinstance(bot_token, str) or not bot_token:
        return None

    raw_expires_at = payload.get("bot_token_expires_at")
    expires_at: datetime | None = None
    if isinstance(raw_expires_at, int) and not isinstance(raw_expires_at, bool):
        expires_at = datetime.fromtimestamp(raw_expires_at, tz=UTC)

    return SlackUdfBotToken(bot_token=bot_token, expires_at=expires_at)


async def get_slack_udf_bot_auth(
    session: AsyncSession, role: Role
) -> SlackChannelBotUdfAuthRead:
    """Return the workspace's Slack channel bot UDF auth configuration."""
    if role.workspace_id is None:
        return SlackChannelBotUdfAuthRead()
    if role.organization_id is not None and not await is_org_entitled(
        session, role.organization_id, Entitlement.AGENT_CHANNELS_PREVIEW
    ):
        return SlackChannelBotUdfAuthRead()

    stmt = (
        select(
            Workspace.slack_udf_channel_bot_id,
            AgentChannelBot.id,
            AgentChannelBot.workspace_id,
            AgentChannelBot.provider,
            AgentChannelBot.app_owner,
            AgentChannelBot.status,
            AgentChannelBot.agent_preset_id,
            AgentChannelBot.provider_tenant_id,
            AgentChannelBot.encrypted_credentials,
            AgentPreset.name,
        )
        .outerjoin(
            AgentChannelBot,
            (AgentChannelBot.id == Workspace.slack_udf_channel_bot_id)
            & (AgentChannelBot.workspace_id == Workspace.id),
        )
        .outerjoin(
            AgentPreset,
            (AgentPreset.id == AgentChannelBot.agent_preset_id)
            & (AgentPreset.workspace_id == Workspace.id)
            & (AgentPreset.deleted_at.is_(None)),
        )
        .where(Workspace.id == role.workspace_id)
    )
    row = (await session.execute(stmt)).tuples().one_or_none()
    if row is None:
        return SlackChannelBotUdfAuthRead()

    (
        selected_bot_id,
        bot_id,
        bot_workspace_id,
        provider,
        app_owner,
        bot_status,
        agent_preset_id,
        provider_tenant_id,
        encrypted_credentials,
        agent_name,
    ) = row

    if (
        selected_bot_id is None
        or bot_id is None
        or bot_workspace_id != role.workspace_id
        or provider != ChannelBotProvider.SLACK.value
    ):
        return SlackChannelBotUdfAuthRead()

    has_token = (
        encrypted_credentials is not None
        and _read_slack_bot_token(encrypted_credentials, bot_id) is not None
    )
    is_active = bot_status == ChannelBotStatus.ACTIVE.value and has_token

    return SlackChannelBotUdfAuthRead(
        bot_id=bot_id,
        app_owner=ChannelBotAppOwner(app_owner),
        status=ChannelBotStatus(bot_status),
        is_active=is_active,
        agent_preset_id=agent_preset_id,
        agent_name=agent_name,
        provider_tenant_id=provider_tenant_id,
    )


async def set_slack_udf_bot_auth(
    session: AsyncSession, role: Role, bot_id: uuid.UUID | None
) -> SlackChannelBotUdfAuthRead:
    """Select or clear the Slack channel bot used for default-env Slack UDF auth."""
    check_scopes(role, "agent:update", "secret:update")
    if role.workspace_id is None:
        raise TracecatValidationError("Workspace context is required")

    workspace = await session.scalar(
        select(Workspace).where(Workspace.id == role.workspace_id).with_for_update()
    )
    if workspace is None:
        raise TracecatNotFoundError("Workspace not found")

    if bot_id is not None:
        bot = await session.scalar(
            select(AgentChannelBot).where(
                AgentChannelBot.id == bot_id,
                AgentChannelBot.workspace_id == role.workspace_id,
            )
        )
        if bot is None:
            raise TracecatNotFoundError("Slack channel bot not found")
        if bot.provider != ChannelBotProvider.SLACK.value:
            raise TracecatValidationError(
                "Only Slack channel bots can be used for Slack UDF authentication"
            )
        if bot.status != ChannelBotStatus.ACTIVE.value:
            raise TracecatValidationError(
                "Slack channel bot must be active before enabling UDF authentication"
            )
        if _read_slack_bot_token(bot.encrypted_credentials, bot.id) is None:
            raise TracecatValidationError(
                "Slack channel bot has no readable bot token; reconnect it first"
            )

    workspace.slack_udf_channel_bot_id = bot_id
    await session.flush()
    return await get_slack_udf_bot_auth(session, role)


async def clear_slack_udf_bot_auth_if_matches(
    session: AsyncSession, workspace_id: uuid.UUID, bot_id: uuid.UUID
) -> None:
    """Clear ``slack_udf_channel_bot_id`` when the disconnected bot was selected."""
    await session.execute(
        update(Workspace)
        .where(
            Workspace.id == workspace_id,
            Workspace.slack_udf_channel_bot_id == bot_id,
        )
        .values(slack_udf_channel_bot_id=None)
    )


async def resolve_slack_channel_bot_token(role: Role | None) -> SlackUdfBotToken | None:
    """Resolve the active Slack channel bot token for default-env Slack UDFs.

    Returns ``None`` when no bot is configured, the workspace is not entitled,
    the bot is inactive, or its credentials cannot be decrypted.
    """
    if role is None or role.workspace_id is None:
        return None

    async with get_async_session_context_manager() as session:
        if role.organization_id is not None and not await is_org_entitled(
            session, role.organization_id, Entitlement.AGENT_CHANNELS_PREVIEW
        ):
            return None

        stmt = (
            select(
                AgentChannelBot.id,
                AgentChannelBot.encrypted_credentials,
            )
            .join(
                Workspace,
                (Workspace.slack_udf_channel_bot_id == AgentChannelBot.id)
                & (Workspace.id == AgentChannelBot.workspace_id),
            )
            .where(
                Workspace.id == role.workspace_id,
                AgentChannelBot.provider == ChannelBotProvider.SLACK.value,
                AgentChannelBot.status == ChannelBotStatus.ACTIVE.value,
            )
        )
        row = (await session.execute(stmt)).tuples().one_or_none()
        if row is None:
            return None

        bot_id, encrypted_credentials = row
        return _read_slack_bot_token(encrypted_credentials, bot_id)
