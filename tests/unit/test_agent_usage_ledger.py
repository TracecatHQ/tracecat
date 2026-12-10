"""The agent usage ledger: rollup into session totals, partitions and retention.

Tests commit through their own connections to the shared test database, since
the rollup's lock and settling span transactions. The cursor is global, so each
test starts with it past every earlier row.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG
from tracecat.agent.usage import rollup
from tracecat.agent.usage.enums import AgentUsageKind
from tracecat.agent.usage.partitions import maintain_partitions
from tracecat.agent.usage.rollup import COMMIT_LAG, roll_up_usage_batch
from tracecat.db.models import (
    AgentSession,
    AgentUsage,
    AgentUsageRollupCursor,
    Organization,
    Workspace,
)

pytestmark = pytest.mark.anyio

_ORGANIZATION_ID = uuid.uuid4()
_WORKSPACE_ID = uuid.uuid4()


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """No MinIO needed."""
    yield


async def _delete_tenant(session: AsyncSession) -> None:
    """Delete the test organization; its usage cascades with it."""
    await session.execute(sa.delete(Workspace).where(Workspace.id == _WORKSPACE_ID))
    await session.execute(
        sa.delete(Organization).where(Organization.id == _ORGANIZATION_ID)
    )


@pytest.fixture
async def usage_db(db: None) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Sessions on the test database, with a workspace and the cursor past every row."""
    del db
    engine = create_async_engine(TEST_DB_CONFIG.test_url, poolclass=NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as session:
            session.add(
                Organization(
                    id=_ORGANIZATION_ID,
                    name="Usage test organization",
                    slug=f"usage-test-{_ORGANIZATION_ID.hex[:8]}",
                )
            )
            await session.flush()
            session.add(
                Workspace(
                    id=_WORKSPACE_ID,
                    name="usage-test",
                    organization_id=_ORGANIZATION_ID,
                )
            )
            await session.execute(
                sa.update(AgentUsageRollupCursor).values(
                    last_seq=sa.select(
                        sa.func.coalesce(sa.func.max(AgentUsage.seq), 0)
                    ).scalar_subquery()
                )
            )
            await session.commit()
        yield sessions
    finally:
        async with sessions() as session:
            await _delete_tenant(session)
            await session.commit()
        await engine.dispose()


async def _add_sessions(
    sessions: async_sessionmaker[AsyncSession], *ids: uuid.UUID
) -> None:
    async with sessions() as session:
        session.add_all(
            AgentSession(
                id=session_id,
                title="Usage test session",
                workspace_id=_WORKSPACE_ID,
                entity_type="workflow",
                entity_id=uuid.uuid4(),
            )
            for session_id in ids
        )
        await session.commit()


async def _record(
    sessions: async_sessionmaker[AsyncSession],
    session_id: uuid.UUID,
    *,
    cost_usd: str | None = "0.5",
    created_at: datetime | None = None,
) -> None:
    """Insert one call: 10 input, 5 output, 2 cache read and 1 cache write tokens."""
    async with sessions() as session:
        now = await session.scalar(sa.select(sa.func.now()))
        session.add(
            AgentUsage(
                created_at=created_at or now - 2 * COMMIT_LAG,
                organization_id=_ORGANIZATION_ID,
                workspace_id=_WORKSPACE_ID,
                session_id=session_id,
                model_provider="openai",
                model_name="gpt-test",
                service_id="tracecat-llm-gateway",
                input_tokens=10,
                output_tokens=5,
                cache_read_tokens=2,
                cache_write_tokens=1,
                cost_usd=None if cost_usd is None else Decimal(cost_usd),
            )
        )
        await session.commit()


async def _pass(sessions: async_sessionmaker[AsyncSession]) -> int:
    async with sessions() as session:
        added = await roll_up_usage_batch(session)
        await session.commit()
        return added


async def _totals(
    sessions: async_sessionmaker[AsyncSession], session_id: uuid.UUID
) -> tuple[Any, ...]:
    async with sessions() as session:
        row = (
            await session.execute(
                sa.text(
                    "SELECT input_tokens, output_tokens, cache_read_tokens, "
                    "cache_write_tokens, cost_usd, unpriced_call_count "
                    "FROM agent_session WHERE id = :id"
                ),
                {"id": session_id},
            )
        ).one()
        return tuple(row)


async def _last_seq(sessions: async_sessionmaker[AsyncSession]) -> int:
    async with sessions() as session:
        return (await session.scalar(sa.select(AgentUsageRollupCursor.last_seq))) or 0


async def test_rollup_adds_each_row_to_its_session_once(
    usage_db: async_sessionmaker[AsyncSession],
) -> None:
    first, second = uuid.uuid4(), uuid.uuid4()
    await _add_sessions(usage_db, first, second)
    await _record(usage_db, first)
    await _record(usage_db, first, cost_usd=None)
    await _record(usage_db, second, cost_usd="0.25")

    assert await _pass(usage_db) == 3
    assert await _totals(usage_db, first) == (20, 10, 4, 2, Decimal("0.5"), 1)
    assert await _totals(usage_db, second) == (10, 5, 2, 1, Decimal("0.25"), 0)

    # A second pass finds nothing new; a later row counts on the next one.
    assert await _pass(usage_db) == 0
    await _record(usage_db, second)
    assert await _pass(usage_db) == 1
    assert await _totals(usage_db, first) == (20, 10, 4, 2, Decimal("0.5"), 1)
    assert await _totals(usage_db, second) == (20, 10, 4, 2, Decimal("0.75"), 0)


async def test_rollup_drains_in_batches_in_seq_order(
    usage_db: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rollup, "BATCH_SIZE", 2)
    session_id = uuid.uuid4()
    await _add_sessions(usage_db, session_id)
    for _ in range(5):
        await _record(usage_db, session_id)

    assert [await _pass(usage_db) for _ in range(4)] == [2, 2, 1, 0]
    assert await _totals(usage_db, session_id) == (50, 25, 10, 5, Decimal("2.5"), 0)


async def test_rows_inside_the_commit_lag_wait_and_hold_back_later_rows(
    usage_db: async_sessionmaker[AsyncSession],
) -> None:
    session_id = uuid.uuid4()
    await _add_sessions(usage_db, session_id)
    await _record(usage_db, session_id, cost_usd="1")
    async with usage_db() as session:
        now = await session.scalar(sa.select(sa.func.now()))
    await _record(usage_db, session_id, cost_usd="2", created_at=now)
    # Settled, but after the waiting row: the cursor must not pass that row.
    await _record(usage_db, session_id, cost_usd="4")

    assert await _pass(usage_db) == 1
    assert (await _totals(usage_db, session_id))[4] == Decimal("1")

    # Once the waiting row settles, it and the row behind it count.
    async with usage_db() as session:
        await session.execute(
            sa.update(AgentUsage)
            .where(AgentUsage.cost_usd == Decimal("2"))
            .values(created_at=now - 2 * COMMIT_LAG)
        )
        await session.commit()
    assert await _pass(usage_db) == 2
    assert (await _totals(usage_db, session_id))[4] == Decimal("7")


async def test_rollup_moves_past_usage_of_deleted_sessions(
    usage_db: async_sessionmaker[AsyncSession],
) -> None:
    kept, deleted = uuid.uuid4(), uuid.uuid4()
    await _add_sessions(usage_db, kept)
    await _record(usage_db, deleted)
    await _record(usage_db, kept)

    assert await _pass(usage_db) == 2
    assert await _totals(usage_db, kept) == (10, 5, 2, 1, Decimal("0.5"), 0)
    async with usage_db() as session:
        assert await session.scalar(
            sa.select(sa.func.max(AgentUsage.seq))
        ) == await _last_seq(usage_db)


async def test_concurrent_passes_wait_on_the_cursor_and_never_double_count(
    usage_db: async_sessionmaker[AsyncSession],
) -> None:
    session_id = uuid.uuid4()
    await _add_sessions(usage_db, session_id)
    for _ in range(3):
        await _record(usage_db, session_id)

    async with usage_db() as first:
        assert await roll_up_usage_batch(first) == 3
        # The second pass blocks on the cursor row until the first commits.
        second = asyncio.create_task(_pass(usage_db))
        await asyncio.sleep(0.2)
        assert not second.done()
        await first.commit()
    assert await second == 0
    assert await _totals(usage_db, session_id) == (30, 15, 6, 3, Decimal("1.5"), 0)


async def test_a_pass_blocked_on_a_session_row_times_out_and_retries(
    usage_db: async_sessionmaker[AsyncSession],
) -> None:
    session_id = uuid.uuid4()
    await _add_sessions(usage_db, session_id)
    await _record(usage_db, session_id)
    before = await _last_seq(usage_db)

    async with usage_db() as holder:
        await holder.execute(
            sa.select(AgentSession.id)
            .where(AgentSession.id == session_id)
            .with_for_update()
        )
        with pytest.raises(DBAPIError, match="lock timeout"):
            await _pass(usage_db)
        assert await _last_seq(usage_db) == before
        await holder.rollback()

    assert await _pass(usage_db) == 1
    assert await _totals(usage_db, session_id) == (10, 5, 2, 1, Decimal("0.5"), 0)


async def _partitions(session: AsyncSession) -> set[str]:
    rows = await session.execute(
        sa.text(
            "SELECT child.relname FROM pg_inherits AS link "
            "JOIN pg_class AS child ON child.oid = link.inhrelid "
            "WHERE link.inhparent = 'public.agent_usage'::regclass"
        )
    )
    return set(rows.scalars())


async def _usage_count(session: AsyncSession) -> int | None:
    return await session.scalar(
        sa.select(sa.func.count())
        .select_from(AgentUsage)
        .where(AgentUsage.organization_id == _ORGANIZATION_ID)
    )


async def _add_january_2000_partition(session: AsyncSession) -> None:
    await session.execute(
        sa.text(
            "CREATE TABLE public.agent_usage_p200001 PARTITION OF public.agent_usage "
            "FOR VALUES FROM ('2000-01-01+00') TO ('2000-02-01+00')"
        )
    )
    await session.commit()


async def test_partition_maintenance_adds_months_and_drops_expired_ones(
    usage_db: async_sessionmaker[AsyncSession],
) -> None:
    async with usage_db() as session:
        # The database clock, which the partition function uses.
        now = (await session.scalar(sa.text("SELECT now()"))).astimezone(UTC)
        await _add_january_2000_partition(session)
    later = datetime(now.year + 1, now.month, 15, tzinfo=UTC)
    for created_at in (datetime(2000, 1, 15, tzinfo=UTC), now, later):
        await _record(usage_db, uuid.uuid4(), created_at=created_at)
    # Only the January 2000 row is settled; it must be rolled up before it goes.
    assert await _pass(usage_db) == 1

    async with usage_db() as session:
        assert await maintain_partitions(session, retention_days=400) == []
        # Twelve months ahead reaches the row the default partition caught.
        await session.execute(
            sa.text("SELECT public.maintain_agent_usage_partitions(12, 400)")
        )
        await session.commit()

        partitions = await _partitions(session)
        assert "agent_usage_p200001" not in partitions
        assert {f"agent_usage_p{now:%Y%m}", f"agent_usage_p{later:%Y%m}"} <= partitions
        placed = (
            await session.execute(
                sa.text(
                    "SELECT tableoid::regclass::text, kind FROM agent_usage "
                    "WHERE organization_id = :id ORDER BY created_at"
                ),
                {"id": _ORGANIZATION_ID},
            )
        ).all()
        assert placed == [
            (f"agent_usage_p{now:%Y%m}", AgentUsageKind.LLM_CALL),
            (f"agent_usage_p{later:%Y%m}", AgentUsageKind.LLM_CALL),
        ]
        # New partitions get the org policy, so they can't be read around it.
        secured = (
            await session.execute(
                sa.text(
                    "SELECT c.relrowsecurity, count(p.policyname) FROM pg_class AS c "
                    "LEFT JOIN pg_policies AS p ON p.tablename = c.relname "
                    "WHERE c.relname = :name GROUP BY c.relrowsecurity"
                ),
                {"name": f"agent_usage_p{later:%Y%m}"},
            )
        ).one()
        assert tuple(secured) == (True, 1)

        # Deleting the organization deletes its usage, in every partition.
        await _delete_tenant(session)
        assert await _usage_count(session) == 0


async def test_retention_keeps_expired_usage_until_it_is_rolled_up(
    usage_db: async_sessionmaker[AsyncSession],
) -> None:
    async with usage_db() as session:
        await _add_january_2000_partition(session)
    session_id = uuid.uuid4()
    await _add_sessions(usage_db, session_id)
    await _record(usage_db, session_id, created_at=datetime(2000, 1, 15, tzinfo=UTC))
    # No monthly partition: the default partition holds it.
    await _record(usage_db, session_id, created_at=datetime(1999, 6, 15, tzinfo=UTC))

    async with usage_db() as session:
        kept = await maintain_partitions(session, retention_days=400)
        await session.commit()
        assert kept == ["agent_usage_p200001"]
        assert "agent_usage_p200001" in await _partitions(session)
        assert await _usage_count(session) == 2

    assert await _pass(usage_db) == 2
    assert await _totals(usage_db, session_id) == (20, 10, 4, 2, Decimal("1.0"), 0)

    async with usage_db() as session:
        assert await maintain_partitions(session, retention_days=400) == []
        await session.commit()
        assert "agent_usage_p200001" not in await _partitions(session)
        assert await _usage_count(session) == 0


async def test_retention_drops_an_expired_partition_once_the_cursor_passes_its_last_row(
    usage_db: async_sessionmaker[AsyncSession],
) -> None:
    async with usage_db() as session:
        await _add_january_2000_partition(session)
    for _ in range(2):
        await _record(
            usage_db, uuid.uuid4(), created_at=datetime(2000, 1, 15, tzinfo=UTC)
        )
    async with usage_db() as session:
        first_seq, last_seq = (
            await session.scalars(
                sa.select(AgentUsage.seq)
                .where(AgentUsage.organization_id == _ORGANIZATION_ID)
                .order_by(AgentUsage.seq)
            )
        ).all()

    for cursor_seq, kept in ((first_seq, ["agent_usage_p200001"]), (last_seq, [])):
        async with usage_db() as session:
            await session.execute(
                sa.update(AgentUsageRollupCursor).values(last_seq=cursor_seq)
            )
            assert await maintain_partitions(session, retention_days=400) == kept
            await session.commit()
            assert ("agent_usage_p200001" in await _partitions(session)) == bool(kept)


@pytest.mark.parametrize(
    ("months_ahead", "retention_days"), [(-1, 400), (25, 400), (3, 0)]
)
async def test_partition_maintenance_rejects_unsafe_arguments(
    usage_db: async_sessionmaker[AsyncSession], months_ahead: int, retention_days: int
) -> None:
    async with usage_db() as session:
        with pytest.raises(DBAPIError, match="must be"):
            await session.execute(
                sa.text("SELECT public.maintain_agent_usage_partitions(:m, :d)"),
                {"m": months_ahead, "d": retention_days},
            )
