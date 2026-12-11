"""Which users turned a notification type off."""

from __future__ import annotations

import uuid
from collections.abc import Collection

from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.notifications.registry import AnyNotificationType


async def users_with_type_disabled(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    notification_type: AnyNotificationType,
    user_ids: Collection[uuid.UUID],
) -> set[uuid.UUID]:
    """Return the users among ``user_ids`` who do not receive this type.

    Until users can store preferences, every user has each type's default.
    """
    del session, organization_id
    if notification_type.default_enabled:
        return set()
    return set(user_ids)
