"""The channel each external-channel session's linked provider thread is in."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from urllib.parse import quote

from pydantic import JsonValue
from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.channels.bots.provider import get_channel_bot_admin
from tracecat.agent.channels.enums import ChannelBotProvider
from tracecat.agent.channels.messages import ChannelMessage
from tracecat.agent.channels.schemas import SessionChannelThread
from tracecat.agent.channels.users.service import linked_senders
from tracecat.agent.session.enums import UserMessageOrigin
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.auth.types import Role
from tracecat.authz.controls import has_scope
from tracecat.db.models import (
    AgentChannelBot,
    AgentSession,
    AgentSessionHistory,
    AgentSessionThread,
)
from tracecat.tiers.access import is_org_entitled
from tracecat.tiers.enums import Entitlement


def _slack_thread_url(provider_thread_id: dict[str, JsonValue]) -> str | None:
    """The Slack web client link to a thread, from the IDs its link stores."""
    team_id = provider_thread_id.get("team_id")
    channel_id = provider_thread_id.get("channel_id")
    thread_ts = provider_thread_id.get("thread_ts")
    if not (
        isinstance(team_id, str)
        and isinstance(channel_id, str)
        and isinstance(thread_ts, str)
        and team_id
        and channel_id
        and thread_ts
    ):
        return None
    return (
        f"https://app.slack.com/client/{quote(team_id, safe='')}/"
        f"{quote(channel_id, safe='')}/thread/"
        f"{quote(channel_id, safe='')}-{quote(thread_ts, safe='.')}"
    )


async def channel_threads_by_session(
    session: AsyncSession,
    role: Role,
    sessions: Sequence[AgentSession],
) -> dict[uuid.UUID, SessionChannelThread]:
    """The linked thread's channel by external-channel session ID, in one query."""
    session_ids = [
        s.id for s in sessions if s.entity_type == AgentSessionEntity.EXTERNAL_CHANNEL
    ]
    return await channel_threads(session, role, session_ids)


async def channel_threads(
    session: AsyncSession,
    role: Role,
    session_ids: Sequence[uuid.UUID],
) -> dict[uuid.UUID, SessionChannelThread]:
    """The linked thread's channel by session ID, for any session type; empty without
    the channel bots preview or `agent:read`, which the channel bot API requires."""
    if (
        not session_ids
        or role.workspace_id is None
        or role.organization_id is None
        or not has_scope(role.scopes or frozenset(), "agent:read")
        or (admin := get_channel_bot_admin()) is None
        or not await is_org_entitled(
            session, role.organization_id, Entitlement.AGENT_CHANNELS_PREVIEW
        )
    ):
        return {}
    stmt = (
        select(
            AgentSessionThread.session_id,
            AgentSessionThread.bot_id,
            AgentSessionThread.provider_thread_id,
            AgentChannelBot.provider,
            AgentChannelBot.provider_bot_user_id,
        )
        .join(AgentChannelBot, AgentChannelBot.id == AgentSessionThread.bot_id)
        .where(
            AgentSessionThread.workspace_id == role.workspace_id,
            AgentSessionThread.session_id.in_(session_ids),
        )
    )
    result = await session.execute(stmt)
    threads: dict[uuid.UUID, SessionChannelThread] = {}
    for session_id, bot_id, thread_id, provider_name, bot_user in result.tuples():
        provider = ChannelBotProvider(provider_name)
        channel_id = admin.thread_channel_id(provider, thread_id)
        if channel_id is not None:
            threads[session_id] = SessionChannelThread(
                bot_id=bot_id,
                provider=provider,
                provider_channel_id=channel_id,
                provider_bot_user_id=bot_user,
                thread_url=(
                    _slack_thread_url(thread_id)
                    if provider is ChannelBotProvider.SLACK
                    else None
                ),
            )
    return threads


async def channel_thread_starters(
    session: AsyncSession,
    role: Role,
    session_ids: Sequence[uuid.UUID],
) -> dict[uuid.UUID, uuid.UUID]:
    """Who sent each session's first channel message, by session ID: its stored
    author, else the sender's linked org member.

    Display only: the session list shows it as Created by; it never owns the session.
    """
    if not session_ids or role.workspace_id is None or role.organization_id is None:
        return {}
    first_messages = await session.execute(
        select(
            AgentSessionHistory.session_id,
            AgentSessionHistory.author_id,
            # Only an unauthored row needs its body decoded.
            case(
                (AgentSessionHistory.author_id.is_(None), AgentSessionHistory.content)
            ),
        )
        .where(
            AgentSessionHistory.workspace_id == role.workspace_id,
            AgentSessionHistory.session_id.in_(session_ids),
            AgentSessionHistory.origin == UserMessageOrigin.CHANNEL,
        )
        .distinct(AgentSessionHistory.session_id)
        .order_by(AgentSessionHistory.session_id, AgentSessionHistory.surrogate_id)
    )
    starters: dict[uuid.UUID, uuid.UUID] = {}
    unauthored: dict[uuid.UUID, ChannelMessage] = {}
    for session_id, author_id, content in first_messages.tuples():
        if author_id is not None:
            starters[session_id] = author_id
        elif (message := ChannelMessage.find(content)) is not None:
            unauthored[session_id] = message
    senders = await linked_senders(
        session, organization_id=role.organization_id, messages=unauthored
    )
    starters |= {session_id: user.id for session_id, user in senders.items()}
    return starters
