"""Resolve the legacy Slack sink for an external-channel session."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass

from sqlalchemy import exists, select

from tracecat.agent.channels.legacy.schemas import ChannelType
from tracecat.agent.channels.legacy.service import (
    PENDING_SLACK_BOT_TOKEN,
    AgentChannelService,
)
from tracecat.agent.channels.legacy.sinks.slack import SlackStreamSink
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.agent.stream.sinks import SessionEventSink
from tracecat.db.engine import get_async_session_tenant_context_manager
from tracecat.db.models import AgentChannelToken, AgentSession, AgentSessionThread
from tracecat.exceptions import TracecatValidationError
from tracecat.logger import logger


@dataclass(frozen=True, kw_only=True, slots=True)
class ResolvedSlackContext:
    """Parsed and validated Slack channel context for sink construction."""

    channel_id: str
    thread_ts: str
    recipient_user_id: str | None = None
    recipient_team_id: str | None = None
    reaction_ts: str | None = None

    @classmethod
    def from_channel_context(
        cls,
        ctx: Mapping[str, object],
    ) -> ResolvedSlackContext | None:
        """Parse a channel_context dict into a validated context, or None on failure."""
        channel_id = ctx.get("channel_id")
        thread_ts = ctx.get("thread_ts")
        if not isinstance(channel_id, str) or not isinstance(thread_ts, str):
            return None

        recipient_user_id = ctx.get("user_id")
        recipient_team_id = ctx.get("team_id")
        reaction_ts = ctx.get("message_ts")
        if not isinstance(reaction_ts, str):
            reaction_ts = ctx.get("event_ts")

        return cls(
            channel_id=channel_id,
            thread_ts=thread_ts,
            recipient_user_id=recipient_user_id
            if isinstance(recipient_user_id, str)
            else None,
            recipient_team_id=recipient_team_id
            if isinstance(recipient_team_id, str)
            else None,
            reaction_ts=reaction_ts if isinstance(reaction_ts, str) else None,
        )


async def build_legacy_channel_sink(
    *, session_id: uuid.UUID, workspace_id: uuid.UUID
) -> SessionEventSink | None:
    """Build the legacy Slack sink for an external-channel session.

    Args:
        session_id: The agent session producing events.
        workspace_id: The session's workspace.

    Returns:
        The Slack sink, or None when the session has no token-based channel
        or a channel bot owns its thread.
    """

    # Called from the agent executor activity, which has no ctx_role.
    async with get_async_session_tenant_context_manager(
        workspace_id=workspace_id
    ) as session:
        stmt = select(AgentSession).where(
            AgentSession.id == session_id,
            AgentSession.workspace_id == workspace_id,
        )
        result = await session.execute(stmt)
        agent_session = result.scalar_one_or_none()

        if agent_session is None:
            logger.warning(
                "Agent session not found for stream sink resolution",
                session_id=session_id,
            )
            return None

        if agent_session.entity_type != AgentSessionEntity.EXTERNAL_CHANNEL.value:
            return None

        # A channel bot took over this thread and renders its replies;
        # streaming here too would double them.
        bot_linked = await session.execute(
            select(exists().where(AgentSessionThread.session_id == session_id))
        )
        if bot_linked.scalar():
            return None

        if not isinstance(agent_session.channel_context, dict):
            logger.warning(
                "External channel session missing channel_context; falling back to Redis",
                session_id=session_id,
            )
            return None

        channel_context = agent_session.channel_context
        channel_type = channel_context.get("channel_type")
        if not isinstance(channel_type, str):
            # Backward-compatible inference for existing Slack channel context.
            if isinstance(channel_context.get("channel_id"), str) and isinstance(
                channel_context.get("thread_ts"), str
            ):
                channel_type = ChannelType.SLACK.value

        if channel_type != ChannelType.SLACK.value:
            logger.warning(
                "Unsupported external channel type; falling back to Redis",
                session_id=session_id,
                channel_type=channel_type,
            )
            return None

        slack_ctx = ResolvedSlackContext.from_channel_context(channel_context)
        if slack_ctx is None:
            logger.warning(
                "Slack channel context missing channel_id/thread_ts; falling back to Redis",
                session_id=session_id,
                channel_context=channel_context,
            )
            return None

        preset_id = agent_session.agent_preset_id or agent_session.entity_id
        token_stmt = (
            select(AgentChannelToken)
            .where(
                AgentChannelToken.workspace_id == workspace_id,
                AgentChannelToken.agent_preset_id == preset_id,
                AgentChannelToken.channel_type == ChannelType.SLACK.value,
                AgentChannelToken.is_active.is_(True),
            )
            .order_by(AgentChannelToken.updated_at.desc())
            .limit(1)
        )
        token_result = await session.execute(token_stmt)
        channel_token = token_result.scalar_one_or_none()
        if channel_token is None:
            logger.warning(
                "Active Slack channel token not found; falling back to Redis",
                session_id=session_id,
                preset_id=preset_id,
            )
            return None

        try:
            config = AgentChannelService.parse_stored_channel_config(
                channel_type=ChannelType.SLACK,
                config_payload=channel_token.config,
            )
        except TracecatValidationError:
            logger.exception(
                "Slack token config is invalid; falling back to Redis",
                session_id=session_id,
                token_id=channel_token.id,
            )
            return None

        logger.info(
            "Using Slack stream sink for external channel session",
            session_id=session_id,
            workspace_id=workspace_id,
            channel_type=ChannelType.SLACK.value,
            slack_channel_id=slack_ctx.channel_id,
            reaction_ts=slack_ctx.reaction_ts,
        )
        if config.slack_bot_token == PENDING_SLACK_BOT_TOKEN:
            logger.warning(
                "Slack bot token is pending OAuth install; falling back to Redis",
                session_id=session_id,
                token_id=channel_token.id,
            )
            return None
        return SlackStreamSink(
            slack_bot_token=config.slack_bot_token,
            channel_id=slack_ctx.channel_id,
            thread_ts=slack_ctx.thread_ts,
            recipient_user_id=slack_ctx.recipient_user_id,
            recipient_team_id=slack_ctx.recipient_team_id,
            reaction_ts=slack_ctx.reaction_ts,
            session_id=str(session_id),
            workspace_id=str(workspace_id),
        )
