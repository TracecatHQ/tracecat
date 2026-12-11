"""Which users turned a notification type off."""

from __future__ import annotations

import uuid
from collections.abc import Collection

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.db.models import NotificationPreference
from tracecat.notifications.enums import NotificationChannel
from tracecat.notifications.registry import AnyNotificationType


async def users_with_type_disabled(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    notification_type: AnyNotificationType,
    user_ids: Collection[uuid.UUID],
) -> set[uuid.UUID]:
    """Return the users among ``user_ids`` who do not receive this type.

    A user with no stored choice gets the type's default.
    """
    if not user_ids:
        return set()
    rows = await session.execute(
        select(NotificationPreference.user_id, NotificationPreference.enabled).where(
            NotificationPreference.organization_id == organization_id,
            NotificationPreference.type == notification_type.key,
            NotificationPreference.channel == NotificationChannel.IN_APP,
            NotificationPreference.user_id.in_(list(user_ids)),
        )
    )
    choices = dict(rows.tuples().all())
    return {
        user_id
        for user_id in user_ids
        if not choices.get(user_id, notification_type.default_enabled)
    }
