"""Resolve display creators for agent sessions in search results."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from collections.abc import Set as AbstractSet

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.channels.messages import ChannelMessage
from tracecat.agent.channels.types import ChannelIdentity
from tracecat.agent.channels.users.service import linked_members
from tracecat.agent.session.enums import UserMessageOrigin
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.auth.types import Role
from tracecat.chat.enums import MessageKind
from tracecat.db.models import AgentSession, AgentSessionHistory, User


async def _resolve_channel_starters(
    session: AsyncSession,
    role: Role,
    session_ids: AbstractSet[uuid.UUID],
) -> dict[uuid.UUID, uuid.UUID]:
    """Who sent each session's first chat message, when it came from a channel."""
    if not session_ids or role.workspace_id is None or role.organization_id is None:
        return {}

    first_row_ids = (
        select(func.min(AgentSessionHistory.surrogate_id))
        .where(
            AgentSessionHistory.workspace_id == role.workspace_id,
            AgentSessionHistory.session_id.in_(session_ids),
            AgentSessionHistory.kind == MessageKind.CHAT_MESSAGE.value,
        )
        .group_by(AgentSessionHistory.session_id)
    )
    roots = await session.execute(
        select(
            AgentSessionHistory.session_id,
            AgentSessionHistory.author_id,
            AgentSessionHistory.content,
        ).where(
            AgentSessionHistory.workspace_id == role.workspace_id,
            AgentSessionHistory.surrogate_id.in_(first_row_ids),
            AgentSessionHistory.origin == UserMessageOrigin.CHANNEL,
        )
    )

    starter_ids: dict[uuid.UUID, uuid.UUID] = {}
    unauthored: dict[uuid.UUID, ChannelIdentity] = {}
    for session_id, author_id, content in roots.tuples():
        if author_id is not None:
            starter_ids[session_id] = author_id
        elif (message := ChannelMessage.find(content)) and (
            identity := message.sender_identity()
        ):
            unauthored[session_id] = identity

    members = await linked_members(
        session,
        organization_id=role.organization_id,
        identities=set(unauthored.values()),
    )
    starter_ids |= {
        session_id: members[identity].id
        for session_id, identity in unauthored.items()
        if identity in members
    }
    return starter_ids


async def resolve_session_creators(
    session: AsyncSession,
    role: Role,
    sessions: Sequence[AgentSession],
) -> dict[uuid.UUID, User]:
    """Display creator per session: `created_by`, else the channel session's starter.

    Display only; never writes ownership.
    """
    creator_ids_by_session: dict[uuid.UUID, uuid.UUID] = {
        s.id: s.created_by for s in sessions if s.created_by is not None
    }
    starter_session_ids = {
        s.id
        for s in sessions
        # A workflow's turn may lead the thread, so any workflow turn hides the starter.
        if s.created_by is None
        and s.source_wf_exec_id is None
        and s.entity_type == AgentSessionEntity.EXTERNAL_CHANNEL
    }
    creator_ids_by_session.update(
        await _resolve_channel_starters(session, role, starter_session_ids)
    )
    if not creator_ids_by_session:
        return {}

    users = await session.scalars(
        select(User).where(
            User.id.in_(set(creator_ids_by_session.values()))  # pyright: ignore[reportAttributeAccessIssue]
        )
    )
    users_by_id = {u.id: u for u in users}

    return {
        session_id: user
        for session_id, user_id in creator_ids_by_session.items()
        if (user := users_by_id.get(user_id)) is not None
    }
