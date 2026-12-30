"""Which sessions count as a user's own chats."""

from __future__ import annotations

import uuid

from sqlalchemy import ColumnElement, and_, or_, select
from sqlalchemy.sql import Select

from tracecat.agent.session.types import AgentSessionEntity
from tracecat.db.models import AgentSession, AgentSessionHistory


def authored_session_ids(user_id: uuid.UUID) -> Select[tuple[uuid.UUID]]:
    """Sessions this user sent a message in: what participation means."""
    return select(AgentSessionHistory.session_id).where(
        AgentSessionHistory.author_id == user_id
    )


def participating_clause(user_id: uuid.UUID) -> ColumnElement[bool]:
    """Workspace chats the user created, and workspace chats or channel
    sessions the user sent a message in."""
    return or_(
        and_(
            AgentSession.entity_type == AgentSessionEntity.WORKSPACE_CHAT.value,
            AgentSession.created_by == user_id,
        ),
        and_(
            AgentSession.entity_type.in_(
                [
                    AgentSessionEntity.WORKSPACE_CHAT.value,
                    AgentSessionEntity.EXTERNAL_CHANNEL.value,
                ]
            ),
            AgentSession.id.in_(authored_session_ids(user_id)),
        ),
    )
