"""The ledger's rollup queue: trigger, concurrent rollups, upgrade backfill, and forks."""

from __future__ import annotations

import asyncio
import importlib.util
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from types import ModuleType

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.conftest import AGENT_USAGE_COUNTERS_MIGRATION
from tests.unit.agent_usage_fixtures import SeededUsageTenant, seed_usage_tenant
from tracecat.agent.usage import rollup as rollup_mod
from tracecat.agent.usage.enums import (
    AgentUsageScope,
)
from tracecat.agent.usage.rollup import drain_usage_pending, rollup_usage_pending_batch
from tracecat.agent.usage.service import record_llm_usage
from tracecat.agent.usage.types import (
    LLMCallTarget,
    LLMUsage,
    LLMUsageAttribution,
    LLMUsageClaim,
)
from tracecat.db.models import (
    AgentSession,
    AgentSessionUsage,
    AgentUsageCounter,
    AgentUsageEvent,
    AgentUsagePending,
)

pytestmark = pytest.mark.anyio


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """No MinIO needed."""
    yield


@pytest.fixture
async def tenant(
    db: None, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[SeededUsageTenant]:
    del db
    async with seed_usage_tenant(monkeypatch, preset_on_root=True) as seeded:
        yield seeded


def _migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        AGENT_USAGE_COUNTERS_MIGRATION.stem, AGENT_USAGE_COUNTERS_MIGRATION
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _execute_script(session: AsyncSession, sql: str) -> None:
    """Run multi-statement migration SQL, which asyncpg prepares only one at a time."""
    connection = await session.connection()
    raw = await connection.get_raw_connection()
    driver = raw.driver_connection
    assert driver is not None
    await driver.execute(sql)


def _main_style_row(
    tenant: SeededUsageTenant,
    *,
    session_id: uuid.UUID,
    agent_preset_id: uuid.UUID | None,
    input_tokens: int = 100,
) -> sa.Insert:
    """A ledger insert with only the columns the previous release writes."""
    return sa.insert(AgentUsageEvent).values(
        organization_id=tenant.org_id,
        workspace_id=tenant.ws1_id,
        session_id=session_id,
        agent_preset_id=agent_preset_id,
        model_provider="anthropic",
        model_name="claude-priced",
        catalog_id=tenant.priced_catalog_id,
        service_id="tracecat-llm-gateway",
        input_tokens=input_tokens,
        output_tokens=10,
        cache_read_tokens=0,
        cache_write_tokens=0,
        cost_usd=Decimal("0.12"),
    )


async def _record(
    tenant: SeededUsageTenant,
    *,
    input_tokens: int = 100,
    call_id: uuid.UUID | None = None,
    created_at: datetime | None = None,
) -> None:
    await record_llm_usage(
        LLMUsageAttribution(
            session_id=tenant.root_session_id,
            workspace_id=tenant.ws1_id,
            organization_id=tenant.org_id,
            agent_preset_id=tenant.preset_id,
            root_session_id=tenant.root_session_id,
            root_preset_id=tenant.preset_id,
        ),
        service_id="tracecat-llm-gateway",
        target=LLMCallTarget(
            model_provider="anthropic",
            model_name="claude-priced",
            catalog_id=tenant.priced_catalog_id,
        ),
        usage=LLMUsage(input_tokens=input_tokens, output_tokens=10),
        call_id=call_id or uuid.uuid4(),
        created_at=created_at or datetime.now(UTC),
    )


async def _counter(
    session: AsyncSession,
    tenant: SeededUsageTenant,
    scope_type: AgentUsageScope,
    scope_id: uuid.UUID,
) -> tuple[int, int, int]:
    """``(call_count, input_tokens, output_tokens)`` summed over periods."""
    row = (
        await session.execute(
            sa.select(
                sa.func.coalesce(sa.func.sum(AgentUsageCounter.call_count), 0),
                sa.func.coalesce(sa.func.sum(AgentUsageCounter.input_tokens), 0),
                sa.func.coalesce(sa.func.sum(AgentUsageCounter.output_tokens), 0),
            ).where(
                AgentUsageCounter.organization_id == tenant.org_id,
                AgentUsageCounter.scope_type == scope_type.value,
                AgentUsageCounter.scope_id == scope_id,
            )
        )
    ).one()
    return int(row[0]), int(row[1]), int(row[2])


async def _ledger(
    session: AsyncSession, tenant: SeededUsageTenant
) -> tuple[int, int, int]:
    row = (
        await session.execute(
            sa.select(
                sa.func.count(),
                sa.func.coalesce(sa.func.sum(AgentUsageEvent.input_tokens), 0),
                sa.func.coalesce(sa.func.sum(AgentUsageEvent.output_tokens), 0),
            ).where(AgentUsageEvent.organization_id == tenant.org_id)
        )
    ).one()
    return int(row[0]), int(row[1]), int(row[2])


async def _pending(session: AsyncSession, tenant: SeededUsageTenant) -> int:
    count = await session.scalar(
        sa.select(sa.func.count())
        .select_from(AgentUsagePending)
        .join(
            AgentUsageEvent,
            sa.and_(
                AgentUsageEvent.seq == AgentUsagePending.seq,
                AgentUsageEvent.created_at == AgentUsagePending.created_at,
            ),
        )
        .where(AgentUsageEvent.organization_id == tenant.org_id)
    )
    return int(count or 0)


async def _org_counter(tenant: SeededUsageTenant) -> tuple[int, int, int]:
    async with tenant.sessions() as session:
        return await _counter(
            session, tenant, AgentUsageScope.ORGANIZATION, tenant.org_id
        )


async def test_row_committed_after_a_later_numbered_row_is_counted(
    tenant: SeededUsageTenant,
) -> None:
    """A rollup that ran past a later sequence number still counts an earlier row committed afterwards."""
    async with tenant.sessions() as early:
        early_seq = (
            await early.execute(
                _main_style_row(
                    tenant, session_id=tenant.root_session_id, agent_preset_id=None
                ).returning(AgentUsageEvent.seq)
            )
        ).scalar_one()
        async with tenant.sessions() as late:
            late_seq = (
                await late.execute(
                    _main_style_row(
                        tenant, session_id=tenant.root_session_id, agent_preset_id=None
                    ).returning(AgentUsageEvent.seq)
                )
            ).scalar_one()
            await late.commit()
        assert late_seq > early_seq
        await drain_usage_pending()
        assert (await _org_counter(tenant))[0] == 1
        await early.commit()

    await drain_usage_pending()
    assert await _org_counter(tenant) == (2, 200, 20)


async def test_long_open_write_transaction_delays_only_its_own_row(
    tenant: SeededUsageTenant,
) -> None:
    """The rollup neither waits for nor skips past an uncommitted ledger write."""
    async with tenant.sessions() as open_write:
        await open_write.execute(
            _main_style_row(
                tenant, session_id=tenant.root_session_id, agent_preset_id=None
            )
        )
        for _ in range(3):
            await _record(tenant)
        await asyncio.wait_for(drain_usage_pending(), timeout=10)
        assert (await _org_counter(tenant))[0] == 3
        await open_write.commit()

    await drain_usage_pending()
    async with tenant.sessions() as session:
        assert (await _org_counter(tenant))[0] == 4
        assert await _pending(session, tenant) == 0


async def test_two_workers_and_a_rolled_back_batch_count_each_row_once(
    tenant: SeededUsageTenant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rows a rolled-back batch held are counted later, once; concurrent workers never share a row."""
    total = 40
    for i in range(total):
        await _record(tenant, input_tokens=100 + i)

    async def worker() -> int:
        added = 0
        while True:
            async with tenant.sessions() as session:
                rows = await rollup_usage_pending_batch(session)
                await session.commit()
            added += rows
            if rows == 0:
                return added

    async with tenant.sessions() as doomed:
        monkeypatch.setattr(rollup_mod, "DEFAULT_BATCH_SIZE", 10)
        assert await rollup_usage_pending_batch(doomed) == 10
        monkeypatch.setattr(rollup_mod, "DEFAULT_BATCH_SIZE", 7)
        # Workers skip the held rows and wait on its counter locks until it rolls back.
        workers = asyncio.gather(worker(), worker())
        await asyncio.sleep(0.5)
        await doomed.rollback()
        counts = await asyncio.wait_for(workers, timeout=30)
    assert sum(counts) == total

    await drain_usage_pending()
    async with tenant.sessions() as session:
        ledger = await _ledger(session, tenant)
        assert ledger[0] == total
        for scope_type, scope_id in (
            (AgentUsageScope.ORGANIZATION, tenant.org_id),
            (AgentUsageScope.WORKSPACE, tenant.ws1_id),
            (AgentUsageScope.SESSION, tenant.root_session_id),
            (AgentUsageScope.AGENT_PRESET, tenant.preset_id),
        ):
            assert await _counter(session, tenant, scope_type, scope_id) == ledger
        assert await _pending(session, tenant) == 0


async def test_retried_save_with_the_same_call_counts_once(
    tenant: SeededUsageTenant,
) -> None:
    call_id, created_at = uuid.uuid4(), datetime.now(UTC)
    await _record(tenant, call_id=call_id, created_at=created_at)
    await _record(tenant, call_id=call_id, created_at=created_at)
    await drain_usage_pending()
    async with tenant.sessions() as session:
        assert (await _ledger(session, tenant))[0] == 1
        assert await _pending(session, tenant) == 0
    assert await _org_counter(tenant) == (1, 100, 10)


async def test_row_written_by_the_previous_release_counts_for_every_scope(
    tenant: SeededUsageTenant,
) -> None:
    """A row with no root columns is resolved by the backfill's rule, so no scope is dropped."""
    async with tenant.sessions() as session:
        await session.execute(
            _main_style_row(
                tenant,
                session_id=tenant.child_session_id,
                agent_preset_id=uuid.uuid4(),
            )
        )
        await session.execute(
            _main_style_row(
                tenant,
                session_id=tenant.root_session_id,
                agent_preset_id=tenant.preset_id,
            )
        )
        await session.commit()

    await drain_usage_pending()
    async with tenant.sessions() as session:
        for scope_type, scope_id in (
            (AgentUsageScope.ORGANIZATION, tenant.org_id),
            (AgentUsageScope.WORKSPACE, tenant.ws1_id),
            (AgentUsageScope.SESSION, tenant.root_session_id),
            (AgentUsageScope.AGENT_PRESET, tenant.preset_id),
        ):
            assert await _counter(session, tenant, scope_type, scope_id) == (
                2,
                200,
                20,
            ), scope_type
        assert await _counter(
            session, tenant, AgentUsageScope.SESSION, tenant.child_session_id
        ) == (0, 0, 0)


async def test_upgrade_backfill_with_concurrent_inserts_matches_the_ledger(
    tenant: SeededUsageTenant,
) -> None:
    """Trigger creation waits out in-flight writes; the backfill and rollup then split the ledger exactly."""
    migration = _migration()
    sessions: async_sessionmaker[AsyncSession] = tenant.sessions
    async with sessions() as session:
        await session.execute(
            sa.text(
                "DROP TRIGGER IF EXISTS trg_agent_usage_event_queue_rollup "
                "ON public.agent_usage_event"
            )
        )
        await session.commit()
    stop = asyncio.Event()
    inserted = 0

    async def old_pod_writer() -> None:
        nonlocal inserted
        while not stop.is_set():
            async with sessions() as session:
                await session.execute(
                    _main_style_row(
                        tenant,
                        session_id=tenant.root_session_id,
                        agent_preset_id=tenant.preset_id,
                    )
                )
                # Holding the write open makes trigger creation wait on it.
                await asyncio.sleep(0.01)
                await session.commit()
            inserted += 1

    try:
        writers = [asyncio.create_task(old_pod_writer()) for _ in range(3)]
        await asyncio.sleep(0.3)
        async with sessions() as session:
            await session.execute(sa.text("SET LOCAL lock_timeout = '10s'"))
            await _execute_script(session, migration.PENDING_TRIGGER_SQL)
            await session.commit()
        await asyncio.sleep(0.2)
        async with sessions() as session:
            await session.execute(sa.text(migration.BACKFILL_LEDGER_COUNTERS_SQL))
            await session.commit()
        await asyncio.sleep(0.2)
        stop.set()
        await asyncio.gather(*writers)
    finally:
        async with sessions() as session:
            await _execute_script(session, migration.PENDING_TRIGGER_SQL)
            await session.commit()

    async with sessions() as session:
        queued = await _pending(session, tenant)
        # Both paths ran: rows before the trigger were backfilled, later ones queued.
        assert 0 < queued < inserted
    await drain_usage_pending()
    async with sessions() as session:
        ledger = await _ledger(session, tenant)
        assert ledger[0] == inserted
        for scope_type, scope_id in (
            (AgentUsageScope.ORGANIZATION, tenant.org_id),
            (AgentUsageScope.WORKSPACE, tenant.ws1_id),
            (AgentUsageScope.SESSION, tenant.root_session_id),
            (AgentUsageScope.AGENT_PRESET, tenant.preset_id),
        ):
            assert await _counter(session, tenant, scope_type, scope_id) == ledger


async def test_forked_session_counts_toward_its_source_agents_preset(
    tenant: SeededUsageTenant,
) -> None:
    """A fork's calls carry the source preset as root preset, so its preset counter covers them."""
    async with tenant.sessions() as session:
        fork = AgentSession(
            title="Root session (continued)",
            workspace_id=tenant.ws1_id,
            entity_type="approval",
            entity_id=uuid.uuid4(),
            forked_from_session_id=tenant.root_session_id,
        )
        session.add(fork)
        await session.commit()
        fork_id = fork.id

    # The fork names no preset; its config carries the source's (durable workflow claim).
    claim = LLMUsageClaim(root_session_id=fork_id, root_preset_id=tenant.preset_id)
    attribution = claim.attribution(
        session_id=fork_id,
        workspace_id=tenant.ws1_id,
        organization_id=tenant.org_id,
    )
    await record_llm_usage(
        attribution,
        service_id="tracecat-llm-gateway",
        target=LLMCallTarget(
            model_provider="anthropic",
            model_name="claude-priced",
            catalog_id=tenant.priced_catalog_id,
        ),
        usage=LLMUsage(input_tokens=150, output_tokens=10),
        call_id=uuid.uuid4(),
        created_at=datetime.now(UTC),
    )
    await drain_usage_pending()

    async with tenant.sessions() as session:
        assert await _counter(
            session, tenant, AgentUsageScope.AGENT_PRESET, tenant.preset_id
        ) == (1, 150, 10)
        # The fork keeps its own session totals; the source session is untouched.
        fork_usage = await session.get(AgentSessionUsage, fork_id)
        assert fork_usage is not None and fork_usage.input_tokens == 150
        assert await session.get(AgentSessionUsage, tenant.root_session_id) is None
        assert await _counter(
            session, tenant, AgentUsageScope.SESSION, tenant.root_session_id
        ) == (0, 0, 0)


async def test_reasoning_tokens_count_once_toward_counters(
    tenant: SeededUsageTenant,
) -> None:
    """The ledger keeps reasoning as a subset of output; counters add output once."""
    await record_llm_usage(
        LLMUsageAttribution(
            session_id=tenant.root_session_id,
            workspace_id=tenant.ws1_id,
            organization_id=tenant.org_id,
            root_session_id=tenant.root_session_id,
            root_preset_id=tenant.preset_id,
        ),
        service_id="tracecat-llm-gateway",
        target=LLMCallTarget(
            model_provider="openai",
            model_name="o-test",
            catalog_id=tenant.priced_catalog_id,
        ),
        usage=LLMUsage(input_tokens=100, output_tokens=50, reasoning_tokens=30),
        call_id=uuid.uuid4(),
        created_at=datetime.now(UTC),
    )
    await drain_usage_pending()
    async with tenant.sessions() as session:
        row = await session.scalar(
            sa.select(AgentUsageEvent).where(
                AgentUsageEvent.organization_id == tenant.org_id
            )
        )
        assert row is not None
        assert (row.output_tokens, row.reasoning_tokens) == (50, 30)
        for scope_type, scope_id in (
            (AgentUsageScope.ORGANIZATION, tenant.org_id),
            (AgentUsageScope.AGENT_PRESET, tenant.preset_id),
        ):
            assert await _counter(session, tenant, scope_type, scope_id) == (
                1,
                100,
                50,
            )


async def test_oversized_usage_saturates_counters_without_blocking_the_queue(
    tenant: SeededUsageTenant,
) -> None:
    """Counts past the column limits saturate, so the shared batch still commits."""
    max_bigint = 2**63 - 1
    max_cost = Decimal("9999999999.9999999999")
    oversized = _main_style_row(
        tenant,
        session_id=tenant.root_session_id,
        agent_preset_id=tenant.preset_id,
        input_tokens=9 * 10**18,
    ).values(cost_usd=Decimal("6000000000"))
    # The first batch overflows its own sum; the second overflows the stored counter.
    for oversized_rows in (2, 1):
        async with tenant.sessions() as session:
            for _ in range(oversized_rows):
                await session.execute(oversized)
            await session.commit()
        await _record(tenant)
        await drain_usage_pending()

    async with tenant.sessions() as session:
        assert await _pending(session, tenant) == 0
        assert await _counter(
            session, tenant, AgentUsageScope.ORGANIZATION, tenant.org_id
        ) == (5, max_bigint, 50)
        cost = await session.scalar(
            sa.select(sa.func.sum(AgentUsageCounter.cost_usd)).where(
                AgentUsageCounter.organization_id == tenant.org_id,
                AgentUsageCounter.scope_type == AgentUsageScope.ORGANIZATION.value,
            )
        )
        assert cost == max_cost
