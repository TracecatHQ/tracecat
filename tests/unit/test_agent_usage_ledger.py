"""The agent usage ledger's partitions and retention.

Tests commit through their own connections to the shared test database, since
partition maintenance runs its DDL in its own transaction.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from decimal import Decimal

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG
from tracecat.agent.usage.enums import AgentUsageKind
from tracecat.agent.usage.partitions import maintain_partitions
from tracecat.db.models import AgentUsage, Organization, Workspace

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
    """Sessions on the test database, with a workspace."""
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
            await session.commit()
        yield sessions
    finally:
        async with sessions() as session:
            await _delete_tenant(session)
            await session.commit()
        await engine.dispose()


async def _record(
    sessions: async_sessionmaker[AsyncSession], *, created_at: datetime
) -> None:
    """Insert one call: 10 input, 5 output, 2 cache read and 1 cache write tokens."""
    async with sessions() as session:
        session.add(
            AgentUsage(
                created_at=created_at,
                organization_id=_ORGANIZATION_ID,
                workspace_id=_WORKSPACE_ID,
                session_id=uuid.uuid4(),
                model_provider="openai",
                model_name="gpt-test",
                service_id="tracecat-llm-gateway",
                input_tokens=10,
                output_tokens=5,
                cache_read_tokens=2,
                cache_write_tokens=1,
                cost_usd=Decimal("0.5"),
            )
        )
        await session.commit()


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
    # June 1999 has no monthly partition, so the default partition holds it.
    for created_at in (
        datetime(1999, 6, 15, tzinfo=UTC),
        datetime(2000, 1, 15, tzinfo=UTC),
        now,
        later,
    ):
        await _record(usage_db, created_at=created_at)

    async with usage_db() as session:
        await maintain_partitions(session, retention_days=400)
        # Twelve months ahead reaches the row the default partition caught.
        await session.execute(
            sa.text("SELECT public.maintain_agent_usage_partitions(12, 400)")
        )
        await session.commit()

        partitions = await _partitions(session)
        assert "agent_usage_p200001" not in partitions
        assert {f"agent_usage_p{now:%Y%m}", f"agent_usage_p{later:%Y%m}"} <= partitions
        # Expired rows are gone; the rest sit in their months' partitions.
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
        # And the parent's per-session index.
        assert (
            await session.scalar(
                sa.text(
                    "SELECT count(*) FROM pg_indexes "
                    "WHERE tablename = :name AND indexdef LIKE '%(session_id)'"
                ),
                {"name": f"agent_usage_p{later:%Y%m}"},
            )
            == 1
        )

        # Deleting the organization deletes its usage, in every partition.
        await _delete_tenant(session)
        assert await _usage_count(session) == 0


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
