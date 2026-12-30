"""Session usage-root lineage."""

from __future__ import annotations

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

_SESSION_ROOT_SQL = sa.text(
    """
    SELECT root_session_id, root_preset_id
    FROM public.agent_session_usage_root(:workspace_id, :session_id)
    """
)


async def resolve_session_usage_root(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    session_id: UUID,
) -> tuple[UUID, UUID | None]:
    """Resolve ``(root_session_id, root_preset_id)`` via the shared SQL lineage function."""
    row = (
        (
            await session.execute(
                _SESSION_ROOT_SQL,
                {"workspace_id": workspace_id, "session_id": session_id},
            )
        )
        .tuples()
        .first()
    )
    if row is not None and row[0] is not None:
        return row[0], row[1]
    # Never attribute a missing session row's call to a subagent preset.
    return session_id, None
