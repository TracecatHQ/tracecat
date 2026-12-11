"""Queue notifications in the producer's own transaction."""

from __future__ import annotations

import uuid

from pydantic import BaseModel, TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.db.models import NotificationOutbox
from tracecat.notifications.registry import NotificationType, get_type
from tracecat.notifications.types import Actor, Audience, SubscribersAudience

AUDIENCES_ADAPTER: TypeAdapter[list[Audience]] = TypeAdapter(list[Audience])


async def enqueue_notification[P: BaseModel](
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    notification_type: NotificationType[P],
    payload: P,
    actor: Actor,
) -> None:
    """Queue a notification for fan-out. Does not commit.

    Call this inside the transaction of the change the notification is about:
    the row commits or rolls back with that change.

    Raises:
        ValueError: The type is not registered, so fan-out could not read it,
            or it sends to subscribers without naming a resource.
    """
    if get_type(notification_type.key) is not notification_type:
        raise ValueError(
            f"Notification type {notification_type.key!r} is not registered"
        )
    audiences = notification_type.audiences(payload)
    if not audiences:
        return
    if notification_type.resource(payload) is None and any(
        isinstance(audience, SubscribersAudience) for audience in audiences
    ):
        raise ValueError(
            f"Notification type {notification_type.key!r} has a subscribers "
            "audience but names no resource"
        )
    session.add(
        NotificationOutbox(
            workspace_id=workspace_id,
            type=notification_type.key,
            payload=payload.model_dump(mode="json"),
            actor_type=actor.type,
            actor_id=actor.id,
            actor_via=actor.via,
            audience=AUDIENCES_ADAPTER.dump_python(audiences, mode="json"),
        )
    )
