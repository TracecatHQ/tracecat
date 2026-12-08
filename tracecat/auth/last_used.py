"""Staleness-throttled, lock-skipping ``last_used_at`` updates for credentials."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from sqlalchemy import ColumnElement, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config
from tracecat.db.engine import AuthSession
from tracecat.db.models import (
    MCPPersonalAccessToken,
    ScimConnection,
    ServiceAccountApiKey,
    WebhookApiKey,
)

type CredentialLastUsedModel = (
    WebhookApiKey | ServiceAccountApiKey | MCPPersonalAccessToken | ScimConnection
)


def _normalize_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def is_last_used_stale(
    last_used_at: datetime | None,
    *,
    now: datetime | None = None,
    interval_seconds: int | None = None,
) -> bool:
    """Return whether ``last_used_at`` is missing or older than the throttle window."""
    if last_used_at is None:
        return True
    interval = (
        config.CREDENTIAL_LAST_USED_UPDATE_INTERVAL_SECONDS
        if interval_seconds is None
        else interval_seconds
    )
    if interval <= 0:
        return True
    current_time = now if now is not None else datetime.now(UTC)
    return _normalize_utc(last_used_at) <= current_time - timedelta(seconds=interval)


async def touch_credential_last_used(
    session: AsyncSession | AuthSession,
    model: type[CredentialLastUsedModel],
    *,
    surrogate_id: int,
    last_used_at: datetime | None,
    extra_where: Sequence[ColumnElement[bool]] = (),
    now: datetime | None = None,
    interval_seconds: int | None = None,
    commit: bool = True,
) -> bool:
    """Record credential use when ``last_used_at`` is missing or stale.

    Skips the write completely when the in-memory timestamp is still inside the
    throttle window. When a write is needed, uses ``FOR NO KEY UPDATE SKIP
    LOCKED`` plus a database-side staleness predicate so concurrent requests on
    the same credential neither queue on a single row lock nor amplify writes,
    and ``GREATEST`` prevents a slower transaction from moving the timestamp
    backwards.

    Returns:
        ``True`` if the conditional update statement was issued, ``False`` if
        skipped because ``last_used_at`` was still fresh.
    """
    current_time = now if now is not None else datetime.now(UTC)
    interval = (
        config.CREDENTIAL_LAST_USED_UPDATE_INTERVAL_SECONDS
        if interval_seconds is None
        else interval_seconds
    )
    if not is_last_used_stale(
        last_used_at,
        now=current_time,
        interval_seconds=interval,
    ):
        return False

    lock_filters: list[ColumnElement[bool]] = [model.surrogate_id == surrogate_id]
    if interval > 0:
        stale_before = (
            now - timedelta(seconds=interval)
            if now is not None
            else func.clock_timestamp() - timedelta(seconds=interval)
        )
        lock_filters.append(
            or_(
                model.last_used_at.is_(None),
                model.last_used_at <= stale_before,
            )
        )
    lock_filters.extend(extra_where)

    # Concurrent requests with the same credential must not queue on this row's
    # lock. `key_share=True` emits FOR NO KEY UPDATE, which conflicts with
    # another `last_used_at` writer (so SKIP LOCKED skips immediately while one
    # is in flight) without conflicting with foreign-key FOR KEY SHARE locks.
    locked_row = (
        select(model.surrogate_id)
        .where(*lock_filters)
        .with_for_update(skip_locked=True, key_share=True)
        .scalar_subquery()
    )
    await session.execute(
        update(model)
        .where(model.surrogate_id == locked_row)
        .values(last_used_at=func.greatest(model.last_used_at, func.clock_timestamp()))
        .returning(model.surrogate_id)
    )
    if commit:
        await session.commit()
    return True
