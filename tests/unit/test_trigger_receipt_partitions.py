"""``trigger_receipt`` partitions: dedupe across days, maintenance and retention.

Tests commit through their own connections to the shared test database, since
partition maintenance runs its DDL in its own transaction.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, date, datetime, time, timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG
from tracecat.db.models import Organization, Trigger, TriggerReceipt, Workspace
from tracecat.triggers.receipt_partitions import (
    DAYS_AHEAD,
    DEDUPE_HORIZON,
    RETENTION,
    maintain_partitions,
)

pytestmark = pytest.mark.anyio

_ORGANIZATION_ID = uuid.uuid4()
_WORKSPACE_ID = uuid.uuid4()
_TRIGGER_ID = uuid.uuid4()


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """No MinIO needed."""
    yield


async def _delete_tenant(session: AsyncSession) -> None:
    """Delete the test organization; its triggers and receipts cascade with it."""
    await session.execute(sa.delete(Workspace).where(Workspace.id == _WORKSPACE_ID))
    await session.execute(
        sa.delete(Organization).where(Organization.id == _ORGANIZATION_ID)
    )


@pytest.fixture
async def receipt_db(db: None) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Sessions on the test database, with a workspace and one trigger."""
    del db
    engine = create_async_engine(TEST_DB_CONFIG.test_url, poolclass=NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as session:
            session.add(
                Organization(
                    id=_ORGANIZATION_ID,
                    name="Receipt test organization",
                    slug=f"receipt-test-{_ORGANIZATION_ID.hex[:8]}",
                )
            )
            await session.flush()
            session.add(
                Workspace(
                    id=_WORKSPACE_ID,
                    name="receipt-test",
                    organization_id=_ORGANIZATION_ID,
                )
            )
            await session.flush()
            session.add(
                Trigger(
                    id=_TRIGGER_ID,
                    workspace_id=_WORKSPACE_ID,
                    kind="event_queue",
                    name="Receipts",
                )
            )
            await session.commit()
        yield sessions
    finally:
        async with sessions() as session:
            await _delete_tenant(session)
            await session.commit()
        await engine.dispose()


async def _today(session: AsyncSession) -> date:
    """Today in UTC by the database clock, which the partition function uses."""
    now = await session.scalar(sa.text("SELECT now()"))
    return now.astimezone(UTC).date()


def _midnight(day: date) -> datetime:
    return datetime.combine(day, time(), tzinfo=UTC)


def _partition_name(day: date) -> str:
    return f"trigger_receipt_p{day:%Y%m%d}"


async def _partitions(session: AsyncSession) -> set[str]:
    rows = await session.execute(
        sa.text(
            "SELECT child.relname FROM pg_inherits AS link "
            "JOIN pg_class AS child ON child.oid = link.inhrelid "
            "WHERE link.inhparent = 'public.trigger_receipt'::regclass"
        )
    )
    return set(rows.scalars())


async def _add_partition(session: AsyncSession, day: date) -> None:
    """Attach a past day's partition, as an earlier maintenance run would have."""
    if _partition_name(day) in await _partitions(session):
        return
    await session.execute(
        sa.text(
            f"CREATE TABLE public.{_partition_name(day)} "
            "PARTITION OF public.trigger_receipt "
            f"FOR VALUES FROM ('{_midnight(day).isoformat()}') "
            f"TO ('{_midnight(day + timedelta(days=1)).isoformat()}')"
        )
    )
    await session.commit()


async def _receive(
    session: AsyncSession,
    *,
    emission_key: str,
    emitted_at: datetime,
    created_at: datetime | None = None,
) -> bool:
    """Insert a receipt the way the relay does; return whether it was new."""
    values: dict[str, object] = {
        "trigger_id": _TRIGGER_ID,
        "workspace_id": _WORKSPACE_ID,
        "emission_key": emission_key,
        "emitted_at": emitted_at,
    }
    if created_at is not None:
        values["created_at"] = created_at
    stmt = (
        insert(TriggerReceipt)
        .values(**values)
        .on_conflict_do_nothing(
            index_elements=["trigger_id", "emission_key", "emitted_at"]
        )
        .returning(TriggerReceipt.emission_key)
    )
    inserted = await session.scalar(stmt)
    await session.commit()
    return inserted is not None


async def _receipt_partitions(session: AsyncSession) -> list[tuple[str, str]]:
    rows = await session.execute(
        sa.text(
            "SELECT emission_key, tableoid::regclass::text FROM trigger_receipt "
            "WHERE trigger_id = :id ORDER BY emission_key"
        ),
        {"id": _TRIGGER_ID},
    )
    return [(key, partition) for key, partition in rows.tuples()]


def test_retention_outlasts_the_dedupe_horizon() -> None:
    # A day is dropped only once everything in it is a full day past the
    # horizon, so no admitted emission can lose its receipt.
    assert RETENTION - DEDUPE_HORIZON >= timedelta(days=1)


async def test_a_retry_after_midnight_still_conflicts(
    receipt_db: async_sessionmaker[AsyncSession],
) -> None:
    async with receipt_db() as session:
        await maintain_partitions(session)
        await session.commit()
        today = await _today(session)
        emitted_at = _midnight(today + timedelta(days=1)) - timedelta(microseconds=1)

        assert await _receive(session, emission_key="late", emitted_at=emitted_at)
        # The retry lands after midnight, but carries the emission's own time,
        # so it routes to the same day's partition and conflicts there.
        retried_at = _midnight(today + timedelta(days=1)) + timedelta(minutes=5)
        assert not await _receive(
            session, emission_key="late", emitted_at=emitted_at, created_at=retried_at
        )
        assert await _receipt_partitions(session) == [("late", _partition_name(today))]


async def test_a_day_without_a_partition_rejects_the_insert(
    receipt_db: async_sessionmaker[AsyncSession],
) -> None:
    # No DEFAULT partition: an emission from a dropped day fails loudly rather
    # than being admitted where its earlier receipt cannot be seen.
    async with receipt_db() as session:
        with pytest.raises(DBAPIError, match="no partition"):
            await _receive(
                session,
                emission_key="ancient",
                emitted_at=datetime(1990, 1, 1, tzinfo=UTC),
            )


async def test_maintenance_adds_days_ahead_and_drops_only_expired_days(
    receipt_db: async_sessionmaker[AsyncSession],
) -> None:
    async with receipt_db() as session:
        today = await _today(session)
        # Ended more than RETENTION ago: dropped.
        expired = today - RETENTION - timedelta(days=1)
        # Ended less than RETENTION ago: kept, with its receipt.
        kept = today - RETENTION
        await _add_partition(session, expired)
        await _add_partition(session, kept)
        assert await _receive(
            session,
            emission_key="old",
            emitted_at=_midnight(kept) + timedelta(hours=12),
        )

        await maintain_partitions(session)
        await session.commit()

        partitions = await _partitions(session)
        assert _partition_name(expired) not in partitions
        assert _partition_name(kept) in partitions
        assert {
            _partition_name(today + timedelta(days=i)) for i in range(DAYS_AHEAD + 1)
        } <= partitions
        assert await _receipt_partitions(session) == [("old", _partition_name(kept))]

        # New partitions get the workspace policy, so they can't be read around it.
        secured = (
            await session.execute(
                sa.text(
                    "SELECT c.relrowsecurity, count(p.policyname) FROM pg_class AS c "
                    "LEFT JOIN pg_policies AS p ON p.tablename = c.relname "
                    "WHERE c.relname = :name GROUP BY c.relrowsecurity"
                ),
                {"name": _partition_name(today + timedelta(days=DAYS_AHEAD))},
            )
        ).one()
        assert tuple(secured) == (True, 1)


async def test_deleting_the_trigger_deletes_its_receipts(
    receipt_db: async_sessionmaker[AsyncSession],
) -> None:
    async with receipt_db() as session:
        await maintain_partitions(session)
        await session.commit()
        today = await _today(session)
        for offset in range(2):
            assert await _receive(
                session,
                emission_key=f"key-{offset}",
                emitted_at=_midnight(today + timedelta(days=offset)),
            )

        await session.execute(sa.delete(Trigger).where(Trigger.id == _TRIGGER_ID))
        await session.commit()
        assert await _receipt_partitions(session) == []


@pytest.mark.parametrize(
    ("days_ahead", "retention_days"), [(-1, 8), (32, 8), (7, 7), (7, 0)]
)
async def test_maintenance_rejects_unsafe_arguments(
    receipt_db: async_sessionmaker[AsyncSession],
    days_ahead: int,
    retention_days: int,
) -> None:
    async with receipt_db() as session:
        with pytest.raises(DBAPIError, match="must be"):
            await session.execute(
                sa.text(
                    "SELECT public.maintain_trigger_receipt_partitions(:ahead, :days)"
                ),
                {"ahead": days_ahead, "days": retention_days},
            )
