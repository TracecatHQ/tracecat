"""Fan queued notifications out to one inbox row per recipient.

1. Claim ready outbox rows by moving ``next_attempt_at`` ahead (a lease) and
   counting the attempt, then commit.
2. For each row, in one transaction: expand its audiences, drop the actor,
   keep current members who can read the resource, apply mute and
   preferences, render the text once, insert the inbox rows, and delete the
   outbox row. The inbox rows and the delete commit together, so each event
   is delivered exactly once.
3. A row that fails is retried with exponential backoff. A row that can never
   succeed (unknown type, invalid payload) or used its last attempt stops
   retrying: ``next_attempt_at`` becomes NULL and ``last_error`` says why.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Final

from opentelemetry import metrics
from pydantic import ValidationError
from sqlalchemy import ColumnElement, and_, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

import tracecat.notifications.builtin  # noqa: F401  (registers built-in types)
from tracecat.authz.controls import has_scope
from tracecat.authz.service import query_effective_scopes_by_user
from tracecat.change_sets.enums import ChangeActorType, ChangeVia
from tracecat.db.engine import get_async_session_bypass_rls_context_manager
from tracecat.db.models import (
    AgentPreset,
    AgentSession,
    Membership,
    Notification,
    NotificationOutbox,
    NotificationSubscription,
    ServiceAccount,
    User,
    Workspace,
)
from tracecat.logger import logger
from tracecat.notifications.enums import SubscriptionState
from tracecat.notifications.outbox import AUDIENCES_ADAPTER
from tracecat.notifications.preferences import users_with_type_disabled
from tracecat.notifications.registry import (
    BODY_MAX_LENGTH,
    LINK_MAX_LENGTH,
    TITLE_MAX_LENGTH,
    AnyNotificationType,
    InvalidNotificationPayloadError,
    UnknownNotificationTypeError,
    parse_payload,
)
from tracecat.notifications.resources import read_scope
from tracecat.notifications.types import (
    Actor,
    Audience,
    Rendered,
    ResourceRef,
    SubscribersAudience,
    UsersAudience,
    WorkspaceAudience,
)

BATCH_SIZE: Final = 100
LEASE: Final = timedelta(seconds=60)
MAX_ATTEMPTS: Final = 10
RETRY_BASE_DELAY: Final = timedelta(seconds=30)
RETRY_MAX_DELAY: Final = timedelta(hours=1)
INSERT_CHUNK_SIZE: Final = 1000
LAST_ERROR_MAX_LENGTH: Final = 2000
ACTOR_NAME_MAX_LENGTH: Final = 255
LEASE_EXPIRED_ERROR: Final = "The last attempt's lease expired before it finished"
_PARKED_COUNT_INTERVAL_SECONDS: Final = 60.0

_EVENT_ID_NAMESPACE: Final = uuid.UUID("6f1c2a0e-8a43-4c2b-9d0e-2f3b9b8c4a11")
"""Namespace for event IDs derived from outbox row IDs, so a retry reuses them."""

_METER = metrics.get_meter("tracecat.notifications")
_ROWS = _METER.create_counter(
    "notifications.dispatch.rows",
    description="Notification outbox rows finished, by outcome: delivered, "
    "retrying or parked.",
)
_RECIPIENTS = _METER.create_counter(
    "notifications.dispatch.recipients",
    description="Inbox rows written by notification fan-out.",
)
_OLDEST_READY_AGE = _METER.create_gauge(
    "notifications.outbox.oldest_ready_age",
    unit="s",
    description="How long the oldest ready notification outbox row has waited; "
    "0 when none.",
)
_PARKED_ROWS = _METER.create_gauge(
    "notifications.outbox.parked_rows",
    description="Notification outbox rows that stopped retrying.",
)
_parked_counted_at: float | None = None


class PermanentFanOutError(Exception):
    """A row that no retry can deliver."""


class FanOutOutcome(StrEnum):
    """How fanning out one claimed row ended."""

    DELIVERED = "delivered"
    RETRYING = "retrying"
    PARKED = "parked"
    LEASE_LOST = "lease_lost"


@dataclass(frozen=True, slots=True)
class ClaimedRow:
    """An outbox row this worker holds the lease on."""

    id: int
    workspace_id: uuid.UUID
    type: str
    # Raw JSONB as stored; the shape depends on the type, so it is validated
    # against the type's payload model and the audience union at fan-out.
    payload: dict[str, object]
    actor: Actor
    audience: list[dict[str, object]]
    attempts: int
    lease_until: datetime


def retry_delay(attempts: int) -> timedelta:
    """Backoff before the next attempt, after ``attempts`` attempts."""
    return min(RETRY_BASE_DELAY * 2 ** max(attempts - 1, 0), RETRY_MAX_DELAY)


def event_id_for(row_id: int) -> uuid.UUID:
    """The event ID every inbox copy of an outbox row shares."""
    return uuid.uuid5(_EVENT_ID_NAMESPACE, str(row_id))


async def sample_backlog() -> bool:
    """Set the backlog gauges and report whether any row is ready to fan out.

    The parked count needs a scan of the stopped rows, so it is sampled at
    most once a minute.
    """
    global _parked_counted_at
    async with get_async_session_bypass_rls_context_manager() as session:
        ready = NotificationOutbox.next_attempt_at <= func.now()
        oldest_age = await session.scalar(
            select(
                func.extract(
                    "epoch", func.now() - func.min(NotificationOutbox.next_attempt_at)
                )
            ).where(ready)
        )
        _OLDEST_READY_AGE.set(max(float(oldest_age or 0.0), 0.0))
        monotonic = time.monotonic()
        if (
            _parked_counted_at is None
            or monotonic - _parked_counted_at >= _PARKED_COUNT_INTERVAL_SECONDS
        ):
            parked = await session.scalar(
                select(func.count()).where(NotificationOutbox.next_attempt_at.is_(None))
            )
            _PARKED_ROWS.set(parked or 0)
            _parked_counted_at = monotonic
    return oldest_age is not None


async def claim_rows(
    session: AsyncSession, *, limit: int = BATCH_SIZE
) -> list[ClaimedRow]:
    """Lease up to ``limit`` ready rows and commit the claim.

    A ready row that already used its last attempt was left by a worker that
    died mid-attempt; it stops here instead of being claimed again.
    """
    await session.execute(
        update(NotificationOutbox)
        .where(
            NotificationOutbox.next_attempt_at <= func.now(),
            NotificationOutbox.attempts >= MAX_ATTEMPTS,
        )
        .values(next_attempt_at=None, last_error=LEASE_EXPIRED_ERROR)
    )
    ready_ids = (
        select(NotificationOutbox.id)
        .where(
            NotificationOutbox.next_attempt_at <= func.now(),
            NotificationOutbox.attempts < MAX_ATTEMPTS,
        )
        .order_by(NotificationOutbox.next_attempt_at, NotificationOutbox.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    result = await session.execute(
        update(NotificationOutbox)
        .where(NotificationOutbox.id.in_(ready_ids.scalar_subquery()))
        .values(
            next_attempt_at=func.clock_timestamp() + LEASE,
            attempts=NotificationOutbox.attempts + 1,
        )
        .returning(
            NotificationOutbox.id,
            NotificationOutbox.workspace_id,
            NotificationOutbox.type,
            NotificationOutbox.payload,
            NotificationOutbox.actor_type,
            NotificationOutbox.actor_id,
            NotificationOutbox.actor_via,
            NotificationOutbox.audience,
            NotificationOutbox.attempts,
            NotificationOutbox.next_attempt_at,
        )
    )
    claimed = [
        ClaimedRow(
            id=row_id,
            workspace_id=workspace_id,
            type=type_key,
            payload=payload,
            actor=Actor(
                type=ChangeActorType(actor_type),
                id=actor_id,
                via=ChangeVia(actor_via) if actor_via else None,
            ),
            audience=audience,
            attempts=attempts,
            lease_until=lease_until,
        )
        for (
            row_id,
            workspace_id,
            type_key,
            payload,
            actor_type,
            actor_id,
            actor_via,
            audience,
            attempts,
            lease_until,
        ) in result.tuples().all()
    ]
    await session.commit()
    return sorted(claimed, key=lambda row: row.id)


def _owned_by(row: ClaimedRow) -> ColumnElement[bool]:
    """Fence a write on the lease this worker holds."""
    return and_(
        NotificationOutbox.id == row.id,
        NotificationOutbox.next_attempt_at == row.lease_until,
    )


async def _workspace_members(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_ids: Sequence[uuid.UUID] | None,
) -> set[uuid.UUID]:
    """Current members of the workspace, limited to ``user_ids`` when given."""
    statement = select(Membership.user_id).where(
        Membership.workspace_id == workspace_id
    )
    if user_ids is not None:
        statement = statement.where(Membership.user_id.in_(user_ids))
    return set((await session.scalars(statement.distinct())).all())


async def _subscribers(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    resource: ResourceRef,
    state: SubscriptionState,
    user_ids: Sequence[uuid.UUID] | None = None,
) -> set[uuid.UUID]:
    statement = select(NotificationSubscription.user_id).where(
        NotificationSubscription.workspace_id == workspace_id,
        NotificationSubscription.resource_type == resource.resource_type,
        NotificationSubscription.resource_id == resource.resource_id,
        NotificationSubscription.state == state,
    )
    if user_ids is not None:
        statement = statement.where(NotificationSubscription.user_id.in_(user_ids))
    return set((await session.scalars(statement)).all())


async def resolve_recipients(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    organization_id: uuid.UUID,
    notification_type: AnyNotificationType,
    resource: ResourceRef | None,
    audiences: Sequence[Audience],
    actor: Actor,
) -> list[uuid.UUID]:
    """Expand audiences and filter them down to who receives the notification.

    Recipients must be current members who can read the resource, or hold
    ``workspace:read`` when there is no resource. Direct targets (named users,
    all members) are notified even if they muted the resource; subscribers
    who muted it are not.
    """
    direct: set[uuid.UUID] = set()
    subscribed: set[uuid.UUID] = set()
    for audience in audiences:
        match audience:
            case UsersAudience(user_ids=user_ids):
                direct.update(user_ids)
            case WorkspaceAudience():
                direct.update(await _workspace_members(session, workspace_id, None))
            case SubscribersAudience() if resource is not None:
                subscribed.update(
                    await _subscribers(
                        session, workspace_id, resource, SubscriptionState.SUBSCRIBED
                    )
                )
            case SubscribersAudience():
                pass
    candidates = direct | subscribed
    if (actor_user_id := actor.user_id) is not None:
        candidates.discard(actor_user_id)
    if not candidates:
        return []
    candidates &= await _workspace_members(session, workspace_id, list(candidates))
    scope = read_scope(resource.resource_type if resource else None)
    scopes_by_user = await query_effective_scopes_by_user(
        session, list(candidates), organization_id, workspace_id
    )
    candidates = {
        user_id
        for user_id in candidates
        if has_scope(scopes_by_user.get(user_id, frozenset()), scope)
    }
    if resource is not None and candidates:
        muted = await _subscribers(
            session,
            workspace_id,
            resource,
            SubscriptionState.MUTED,
            list(candidates),
        )
        candidates -= muted - direct
    if candidates:
        candidates -= await users_with_type_disabled(
            session,
            organization_id=organization_id,
            notification_type=notification_type,
            user_ids=candidates,
        )
    return sorted(candidates)


def _safe_link(link: str | None, *, row_id: int) -> str | None:
    """Keep only links to a path in the app; drop anything else."""
    if link is None:
        return None
    if link.startswith("/") and not link.startswith("//") and "\\" not in link:
        return link[:LINK_MAX_LENGTH]
    logger.warning("Dropped a notification link that is not an app path", row=row_id)
    return None


def _clip(rendered: Rendered, *, row_id: int) -> Rendered:
    return Rendered(
        title=rendered.title[:TITLE_MAX_LENGTH],
        body=rendered.body[:BODY_MAX_LENGTH] if rendered.body else rendered.body,
        link=_safe_link(rendered.link, row_id=row_id),
    )


async def _deliver(session: AsyncSession, row: ClaimedRow) -> int | None:
    """Write the inbox rows and delete the outbox row. Does not commit.

    Returns the number of recipients, or None if this worker lost the lease.

    Raises:
        PermanentFanOutError: The row can never be delivered.
    """
    try:
        notification_type, payload = parse_payload(row.type, row.payload)
    except (UnknownNotificationTypeError, InvalidNotificationPayloadError) as e:
        raise PermanentFanOutError(str(e)) from e
    try:
        audiences = AUDIENCES_ADAPTER.validate_python(row.audience)
    except ValidationError as e:
        raise PermanentFanOutError(
            f"Invalid notification audience: {e.error_count()} errors"
        ) from e
    organization_id = await session.scalar(
        select(Workspace.organization_id).where(Workspace.id == row.workspace_id)
    )
    if organization_id is None:
        raise PermanentFanOutError("The workspace no longer exists")
    resource = notification_type.resource(payload)
    recipients = await resolve_recipients(
        session,
        workspace_id=row.workspace_id,
        organization_id=organization_id,
        notification_type=notification_type,
        resource=resource,
        audiences=audiences,
        actor=row.actor,
    )
    if recipients:
        rendered = _clip(
            await notification_type.render(session, row.workspace_id, payload),
            row_id=row.id,
        )
        event_id = event_id_for(row.id)
        actor_name = await _actor_name(session, row.actor)
        if actor_name is not None:
            actor_name = actor_name[:ACTOR_NAME_MAX_LENGTH]
        for start in range(0, len(recipients), INSERT_CHUNK_SIZE):
            chunk = recipients[start : start + INSERT_CHUNK_SIZE]
            await session.execute(
                pg_insert(Notification)
                .values(
                    [
                        {
                            "id": uuid.uuid4(),
                            "workspace_id": row.workspace_id,
                            "user_id": user_id,
                            "event_id": event_id,
                            "type": row.type,
                            "resource_type": resource.resource_type
                            if resource
                            else None,
                            "resource_id": resource.resource_id if resource else None,
                            "actor_type": row.actor.type,
                            "actor_id": row.actor.id,
                            "actor_via": row.actor.via,
                            "actor_name": actor_name,
                            "title": rendered.title,
                            "body": rendered.body,
                            "link": rendered.link,
                            # now() is fixed per transaction; order by the
                            # moment of delivery instead.
                            "created_at": func.clock_timestamp(),
                        }
                        for user_id in chunk
                    ]
                )
                .on_conflict_do_nothing(index_elements=["event_id", "user_id"])
            )
    deleted = await session.scalar(
        delete(NotificationOutbox)
        .where(_owned_by(row))
        .returning(NotificationOutbox.id)
    )
    if deleted is None:
        return None
    return len(recipients)


async def _actor_name(session: AsyncSession, actor: Actor) -> str | None:
    """The sender's display name now, so the inbox can say who sent it."""
    if actor.id is None:
        return None
    match actor.type:
        case ChangeActorType.USER:
            user = await session.get(User, actor.id)
            if user is None:
                return None
            full_name = " ".join(
                part for part in (user.first_name, user.last_name) if part
            )
            return full_name or user.email
        case ChangeActorType.SERVICE_ACCOUNT:
            return await session.scalar(
                select(ServiceAccount.name).where(ServiceAccount.id == actor.id)
            )
        case ChangeActorType.AGENT:
            return await session.scalar(
                select(AgentPreset.name)
                .join(AgentSession, AgentSession.agent_preset_id == AgentPreset.id)
                .where(AgentSession.id == actor.id)
            )
        case _:
            return None


async def _record_failure(
    row: ClaimedRow, error: str, *, permanent: bool
) -> FanOutOutcome:
    """Schedule the next attempt, or stop the row. Returns the outcome."""
    stop = permanent or row.attempts >= MAX_ATTEMPTS
    next_attempt_at = (
        None if stop else func.clock_timestamp() + retry_delay(row.attempts)
    )
    async with get_async_session_bypass_rls_context_manager() as session:
        await session.execute(
            update(NotificationOutbox)
            .where(_owned_by(row))
            .values(
                next_attempt_at=next_attempt_at,
                last_error=error[:LAST_ERROR_MAX_LENGTH],
            )
        )
        await session.commit()
    return FanOutOutcome.PARKED if stop else FanOutOutcome.RETRYING


async def fan_out_row(row: ClaimedRow) -> FanOutOutcome:
    """Deliver one claimed row. Returns the outcome; never raises for the row."""
    try:
        async with get_async_session_bypass_rls_context_manager() as session:
            delivered = await _deliver(session, row)
            if delivered is None:
                await session.rollback()
                outcome = FanOutOutcome.LEASE_LOST
            else:
                await session.commit()
                _RECIPIENTS.add(delivered)
                outcome = FanOutOutcome.DELIVERED
    except PermanentFanOutError as e:
        logger.warning("Stopped a notification outbox row", row=row.id, error=str(e))
        outcome = await _record_failure(row, str(e), permanent=True)
    except Exception as e:
        logger.warning(
            "Failed to fan out a notification outbox row",
            row=row.id,
            error_type=type(e).__name__,
        )
        outcome = await _record_failure(
            row, f"{type(e).__name__}: {e}", permanent=False
        )
    _ROWS.add(1, {"outcome": outcome.value})
    return outcome


async def dispatch_batch(heartbeat: Callable[[], None] | None = None) -> int:
    """Claim and fan out one batch. Returns how many rows were claimed."""
    async with get_async_session_bypass_rls_context_manager() as session:
        rows = await claim_rows(session)
    for row in rows:
        if heartbeat is not None:
            heartbeat()
        await fan_out_row(row)
    return len(rows)
