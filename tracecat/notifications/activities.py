"""Temporal activity that queues a notification from workflow code.

A workflow has no database transaction to join, so the activity writes the
outbox row in its own short transaction. Callers should run it with a short
timeout and few retries, and swallow its failure, so a notification never
changes a run's outcome.

Only Tracecat's own workflow code calls it, for product notifications such
as a failed run. It skips the checks ``core.notifications.send`` applies to
user-written messages (the broadcast scope and the per-sender rate limit),
because no user chooses its recipients or text.
"""

from __future__ import annotations

import uuid
from typing import Any

from pydantic import BaseModel, Field
from temporalio import activity
from temporalio.exceptions import ApplicationError

import tracecat.notifications.builtin  # noqa: F401  (registers built-in types)
from tracecat.change_sets.actors import ActorIdentity
from tracecat.change_sets.enums import ChangeActorType, ChangeVia
from tracecat.db.engine import get_async_session_tenant_context_manager
from tracecat.notifications.outbox import enqueue_notification
from tracecat.notifications.registry import (
    InvalidNotificationPayloadError,
    UnknownNotificationTypeError,
    parse_payload,
)


class EnqueueNotificationInput(BaseModel):
    """What to queue, with the payload as the type's JSON."""

    workspace_id: uuid.UUID
    type: str
    # The payload's shape depends on ``type``; it is validated against the
    # registered type's payload model before anything is written.
    payload: dict[str, Any]
    actor_type: ChangeActorType
    actor_id: uuid.UUID | None = Field(default=None)
    actor_via: ChangeVia | None = Field(default=None)


@activity.defn
async def enqueue_notification_activity(input: EnqueueNotificationInput) -> None:
    """Queue a notification for fan-out and commit it.

    Raises:
        ApplicationError: Non-retryable when the type is unknown or the
            payload does not match it.
    """
    try:
        notification_type, payload = parse_payload(input.type, input.payload)
    except (UnknownNotificationTypeError, InvalidNotificationPayloadError) as e:
        raise ApplicationError(str(e), type=type(e).__name__, non_retryable=True) from e
    actor = ActorIdentity(type=input.actor_type, id=input.actor_id, via=input.actor_via)
    async with get_async_session_tenant_context_manager(
        workspace_id=input.workspace_id
    ) as session:
        await enqueue_notification(
            session,
            workspace_id=input.workspace_id,
            notification_type=notification_type,
            payload=payload,
            actor=actor,
        )
        await session.commit()
