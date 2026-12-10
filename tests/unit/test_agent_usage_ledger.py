"""The agent usage ledger, rolled up into session totals past a cursor.

Each test gets a database of its own: the cursor is global, so a shared
database would let one test's pass take another's rows.
"""

from __future__ import annotations

import asyncio
import importlib.util
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG
from tracecat.agent.usage.rollup import COMMIT_LAG, roll_up_usage_batch
from tracecat.db.models import AgentUsage, AgentUsageRollupCursor
from tracecat.db.tenant_rls import enable_org_optional_workspace_table_rls

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("db")]

MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "alembic"
    / "versions"
    / "c4e7a2d91b05_add_agent_session_llm_usage_totals.py"
)
# Just the agent_session columns the rollup writes.
_AGENT_SESSION_SQL = """
    CREATE TABLE agent_session (
        id uuid PRIMARY KEY,
        input_tokens bigint NOT NULL DEFAULT 0,
        output_tokens bigint NOT NULL DEFAULT 0,
        cache_read_tokens bigint NOT NULL DEFAULT 0,
        cache_write_tokens bigint NOT NULL DEFAULT 0,
        cost_usd numeric(20, 10) NOT NULL DEFAULT 0,
        unpriced_call_count bigint NOT NULL DEFAULT 0,
        updated_at timestamptz NOT NULL DEFAULT now()
    )
"""


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """No MinIO needed."""
    yield


@pytest.fixture
async def usage_db() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """A database holding the ledger, its cursor and sessions, set up as the migration does."""
    name = f"test_agent_usage_{uuid.uuid4().hex[:8]}"
    admin = sa.create_engine(
        TEST_DB_CONFIG.sys_url_sync, isolation_level="AUTOCOMMIT", poolclass=NullPool
    )
    with admin.connect() as conn:
        conn.execute(sa.text(f'CREATE DATABASE "{name}"'))
    spec = importlib.util.spec_from_file_location(MIGRATION.stem, MIGRATION)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    setup = sa.create_engine(
        TEST_DB_CONFIG.test_url_sync.replace(TEST_DB_CONFIG.test_db_name, name),
        poolclass=NullPool,
    )
    engine: AsyncEngine = create_async_engine(
        TEST_DB_CONFIG.test_url.replace(TEST_DB_CONFIG.test_db_name, name),
        poolclass=NullPool,
    )
    try:
        with setup.begin() as conn:
            # Just enough of ``organization`` for the usage's foreign key.
            conn.execute(sa.text("CREATE TABLE organization (id uuid PRIMARY KEY)"))
            conn.execute(sa.text(_AGENT_SESSION_SQL))
            AgentUsage.metadata.tables[AgentUsage.__tablename__].create(conn)
            AgentUsageRollupCursor.metadata.tables[
                AgentUsageRollupCursor.__tablename__
            ].create(conn)
            conn.execute(
                sa.text(enable_org_optional_workspace_table_rls("agent_usage"))
            )
            conn.execute(sa.text(migration.DEFAULT_PARTITION_SQL))
            conn.execute(sa.text(migration.PARTITION_FUNCTION_SQL))
            conn.execute(sa.text(migration.CREATE_PARTITIONS_SQL))
        setup.dispose()
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        with admin.connect() as conn:
            conn.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


_ORGANIZATION_ID = uuid.uuid4()


async def _add_sessions(
    sessions: async_sessionmaker[AsyncSession], *ids: uuid.UUID
) -> None:
    async with sessions() as session:
        await session.execute(
            sa.text(
                "INSERT INTO organization (id) VALUES (:id) ON CONFLICT DO NOTHING"
            ),
            {"id": _ORGANIZATION_ID},
        )
        for session_id in ids:
            await session.execute(
                sa.text("INSERT INTO agent_session (id) VALUES (:id)"),
                {"id": session_id},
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
                workspace_id=uuid.uuid4(),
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


async def _pass(sessions: async_sessionmaker[AsyncSession], **kwargs: Any) -> int:
    async with sessions() as session:
        added = await roll_up_usage_batch(session, **kwargs)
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
    usage_db: async_sessionmaker[AsyncSession],
) -> None:
    session_id = uuid.uuid4()
    await _add_sessions(usage_db, session_id)
    for _ in range(5):
        await _record(usage_db, session_id)

    assert [await _pass(usage_db, limit=2) for _ in range(4)] == [2, 2, 1, 0]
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


async def test_first_pass_creates_a_missing_cursor_row(
    usage_db: async_sessionmaker[AsyncSession],
) -> None:
    session_id = uuid.uuid4()
    await _add_sessions(usage_db, session_id)
    await _record(usage_db, session_id)
    async with usage_db() as session:
        assert await session.scalar(sa.select(AgentUsageRollupCursor)) is None

    assert await _pass(usage_db) == 1
    assert await _last_seq(usage_db) > 0
