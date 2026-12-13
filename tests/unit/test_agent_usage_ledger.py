"""The agent usage ledger's partitions, retention and session totals.

Tests commit through their own connections to the shared test database, since
partition maintenance runs its DDL in its own transaction and the recorder
commits each call.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import orjson
import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG
from tracecat.agent.sandbox.llm_proxy import LLMRoute, LLMRoutingPlan, LLMSocketProxy
from tracecat.agent.sandbox.llm_usage_meter import LLMUsageRecorder
from tracecat.agent.tokens import mint_llm_token
from tracecat.agent.usage.partitions import maintain_partitions
from tracecat.agent.usage.service import record_llm_usage
from tracecat.agent.usage.types import (
    LLMCallTarget,
    LLMUsage,
    LLMUsageAttribution,
    LLMUsageClaim,
)
from tracecat.db.models import (
    AgentCatalog,
    AgentSession,
    AgentSessionUsage,
    AgentUsageEvent,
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
            AgentUsageEvent(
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
            "WHERE link.inhparent = 'public.agent_usage_event'::regclass"
        )
    )
    return set(rows.scalars())


async def _usage_count(session: AsyncSession) -> int | None:
    return await session.scalar(
        sa.select(sa.func.count())
        .select_from(AgentUsageEvent)
        .where(AgentUsageEvent.organization_id == _ORGANIZATION_ID)
    )


async def _add_january_2000_partition(session: AsyncSession) -> None:
    await session.execute(
        sa.text(
            "CREATE TABLE public.agent_usage_event_p200001 "
            "PARTITION OF public.agent_usage_event "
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
            sa.text("SELECT public.maintain_agent_usage_event_partitions(12, 400)")
        )
        await session.commit()

        partitions = await _partitions(session)
        assert "agent_usage_event_p200001" not in partitions
        assert {
            f"agent_usage_event_p{now:%Y%m}",
            f"agent_usage_event_p{later:%Y%m}",
        } <= partitions
        # Expired rows are gone; the rest sit in their months' partitions.
        placed = (
            await session.execute(
                sa.text(
                    "SELECT tableoid::regclass::text FROM agent_usage_event "
                    "WHERE organization_id = :id ORDER BY created_at"
                ),
                {"id": _ORGANIZATION_ID},
            )
        ).all()
        assert placed == [
            (f"agent_usage_event_p{now:%Y%m}",),
            (f"agent_usage_event_p{later:%Y%m}",),
        ]
        # New partitions get the org policy, so they can't be read around it.
        secured = (
            await session.execute(
                sa.text(
                    "SELECT c.relrowsecurity, count(p.policyname) FROM pg_class AS c "
                    "LEFT JOIN pg_policies AS p ON p.tablename = c.relname "
                    "WHERE c.relname = :name GROUP BY c.relrowsecurity"
                ),
                {"name": f"agent_usage_event_p{later:%Y%m}"},
            )
        ).one()
        assert tuple(secured) == (True, 1)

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
                sa.text("SELECT public.maintain_agent_usage_event_partitions(:m, :d)"),
                {"m": months_ahead, "d": retention_days},
            )


@pytest.fixture
def recorder_uses_usage_db(
    usage_db: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each recorded call opens its own session on the test database."""
    monkeypatch.setattr(
        "tracecat.service.get_async_session_context_manager", lambda: usage_db()
    )


async def _agent_session(sessions: async_sessionmaker[AsyncSession]) -> uuid.UUID:
    async with sessions() as session:
        agent_session = AgentSession(
            title="Usage test session",
            workspace_id=_WORKSPACE_ID,
            entity_type="workflow",
            entity_id=uuid.uuid4(),
        )
        session.add(agent_session)
        await session.commit()
        return agent_session.id


async def _priced_catalog(sessions: async_sessionmaker[AsyncSession]) -> uuid.UUID:
    """An org catalog row; deleted with the organization."""
    async with sessions() as session:
        row = AgentCatalog(
            organization_id=_ORGANIZATION_ID,
            model_provider="openai",
            model_name="model-test",
            model_metadata={
                "input_cost_per_token": 1e-6,
                "output_cost_per_token": 2e-6,
                "cache_read_input_token_cost": 1e-7,
                "cache_creation_input_token_cost": 3e-6,
            },
        )
        session.add(row)
        await session.commit()
        return row.id


async def _record_call(
    session_id: uuid.UUID, usage: LLMUsage, *, catalog_id: uuid.UUID | None = None
) -> None:
    """Record one call, priced only when it names a catalog row."""
    await record_llm_usage(
        LLMUsageAttribution(
            session_id=session_id,
            workspace_id=_WORKSPACE_ID,
            organization_id=_ORGANIZATION_ID,
        ),
        service_id="tracecat-llm-gateway",
        target=LLMCallTarget(
            model_provider="openai", model_name="model-test", catalog_id=catalog_id
        ),
        usage=usage,
    )


_TOTALS = (
    AgentSessionUsage.input_tokens,
    AgentSessionUsage.output_tokens,
    AgentSessionUsage.cache_read_tokens,
    AgentSessionUsage.cache_write_tokens,
    AgentSessionUsage.cost_usd,
)


async def _session_totals(
    session: AsyncSession, session_id: uuid.UUID
) -> tuple[object, ...] | None:
    row = (
        await session.execute(
            sa.select(*_TOTALS).where(AgentSessionUsage.session_id == session_id)
        )
    ).one_or_none()
    return None if row is None else tuple(row)


async def _ledger_sums(
    session: AsyncSession, session_id: uuid.UUID
) -> tuple[object, ...]:
    row = (
        await session.execute(
            sa.select(
                sa.func.sum(AgentUsageEvent.input_tokens),
                sa.func.sum(AgentUsageEvent.output_tokens),
                sa.func.sum(AgentUsageEvent.cache_read_tokens),
                sa.func.sum(AgentUsageEvent.cache_write_tokens),
                # SUM skips null (unpriced) costs and is null when all are.
                sa.func.sum(AgentUsageEvent.cost_usd),
            ).where(AgentUsageEvent.session_id == session_id)
        )
    ).one()
    return tuple(row)


async def _ledger_count(session: AsyncSession, session_id: uuid.UUID) -> int | None:
    return await session.scalar(
        sa.select(sa.func.count())
        .select_from(AgentUsageEvent)
        .where(AgentUsageEvent.session_id == session_id)
    )


async def test_session_totals_equal_the_sum_of_the_session_ledger(
    usage_db: async_sessionmaker[AsyncSession], recorder_uses_usage_db: None
) -> None:
    session_id = await _agent_session(usage_db)
    other_session_id = await _agent_session(usage_db)
    catalog_id = await _priced_catalog(usage_db)
    await _record_call(
        session_id,
        LLMUsage(input_tokens=100, output_tokens=20, cache_read_tokens=300),
    )
    await _record_call(
        session_id,
        LLMUsage(input_tokens=7, output_tokens=3, cache_write_tokens=50),
        catalog_id=catalog_id,
    )
    await _record_call(session_id, LLMUsage(input_tokens=1, cache_read_tokens=9))
    await _record_call(session_id, LLMUsage(output_tokens=5), catalog_id=catalog_id)
    await _record_call(other_session_id, LLMUsage(input_tokens=1000))

    async with usage_db() as session:
        totals = await _session_totals(session, session_id)
        assert totals == await _ledger_sums(session, session_id)
        # Cost sums only the two calls with a catalog row.
        assert totals == (108, 28, 309, 50, Decimal("0.000173"))
        assert await _session_totals(session, other_session_id) == (
            1000,
            0,
            0,
            0,
            None,
        )


async def test_concurrent_calls_all_land_in_the_session_totals(
    usage_db: async_sessionmaker[AsyncSession], recorder_uses_usage_db: None
) -> None:
    session_id = await _agent_session(usage_db)
    catalog_id = await _priced_catalog(usage_db)
    calls = 20
    await asyncio.gather(
        *(
            _record_call(
                session_id,
                LLMUsage(input_tokens=i + 1, output_tokens=1),
                catalog_id=catalog_id,
            )
            for i in range(calls)
        )
    )

    async with usage_db() as session:
        assert await _ledger_count(session, session_id) == calls
        assert await _session_totals(session, session_id) == (
            calls * (calls + 1) // 2,
            calls,
            0,
            0,
            Decimal("0.00025"),
        )


@pytest.mark.parametrize(
    ("priced", "expected_cost"),
    [
        pytest.param((False, False), None, id="all-unpriced"),
        pytest.param((True, False), Decimal("0.000012"), id="priced-then-unpriced"),
        pytest.param((False, True), Decimal("0.000012"), id="unpriced-then-priced"),
    ],
)
async def test_session_cost_is_null_until_a_call_is_priced(
    usage_db: async_sessionmaker[AsyncSession],
    recorder_uses_usage_db: None,
    priced: tuple[bool, bool],
    expected_cost: Decimal | None,
) -> None:
    session_id = await _agent_session(usage_db)
    catalog_id = await _priced_catalog(usage_db)
    for is_priced in priced:
        await _record_call(
            session_id,
            LLMUsage(input_tokens=10, output_tokens=1),
            catalog_id=catalog_id if is_priced else None,
        )

    async with usage_db() as session:
        totals = await _session_totals(session, session_id)
        assert totals == await _ledger_sums(session, session_id)
        assert totals == (20, 2, 0, 0, expected_cost)


async def test_call_for_a_missing_session_is_recorded_without_totals(
    usage_db: async_sessionmaker[AsyncSession], recorder_uses_usage_db: None
) -> None:
    session_id = uuid.uuid4()
    await _record_call(session_id, LLMUsage(input_tokens=10))

    async with usage_db() as session:
        assert await _ledger_count(session, session_id) == 1
        assert await _session_totals(session, session_id) is None


async def _wait_until_blocked_by(
    session: AsyncSession, blocker_pid: int, blocked: asyncio.Task[None]
) -> None:
    """Return once a backend waits on a lock held by ``blocker_pid``.

    Fails when ``blocked`` finishes first, reporting the lock waits last seen
    in this database so the failure names what it was waiting on instead.
    """
    lock_waits: list[tuple[int, list[int], str | None, str]] = []
    while True:
        # pg_stat_activity is cached for the rest of a transaction once read,
        # so without this a backend that connects after the first poll (the
        # recorder opens a new connection) is never seen waiting.
        await session.execute(sa.text("SELECT pg_stat_clear_snapshot()"))
        waiting = await session.scalar(
            sa.text(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE :blocker = ANY(pg_blocking_pids(pid))"
            ),
            {"blocker": blocker_pid},
        )
        if waiting:
            return
        if blocked.done():
            raise AssertionError(
                "The recorder never waited on the session delete "
                f"(deleter pid {blocker_pid}); last lock waits seen: {lock_waits}"
            )
        seen = await session.execute(
            sa.text(
                "SELECT pid, pg_blocking_pids(pid), wait_event, left(query, 200) "
                "FROM pg_stat_activity "
                "WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
        )
        if rows := [tuple(row) for row in seen.tuples().all()]:
            lock_waits = rows
        await asyncio.sleep(0.05)


async def test_session_deleted_mid_write_keeps_the_ledger_row(
    usage_db: async_sessionmaker[AsyncSession], recorder_uses_usage_db: None
) -> None:
    session_id = await _agent_session(usage_db)
    await _record_call(session_id, LLMUsage(input_tokens=10))

    async with usage_db() as deleter, usage_db() as observer:
        deleter_pid = await deleter.scalar(sa.text("SELECT pg_backend_pid()"))
        assert deleter_pid is not None
        await deleter.execute(
            sa.delete(AgentSession).where(AgentSession.id == session_id)
        )
        # The recorder waits on the delete's row lock, then skips the session.
        recording = asyncio.create_task(
            _record_call(session_id, LLMUsage(input_tokens=5))
        )
        await _wait_until_blocked_by(observer, deleter_pid, recording)
        await deleter.commit()
        await recording

    async with usage_db() as session:
        assert await _ledger_count(session, session_id) == 2
        assert await _session_totals(session, session_id) is None


async def test_deleting_the_session_deletes_its_totals_but_not_its_ledger(
    usage_db: async_sessionmaker[AsyncSession], recorder_uses_usage_db: None
) -> None:
    session_id = await _agent_session(usage_db)
    await _record_call(session_id, LLMUsage(input_tokens=10))

    async with usage_db() as session:
        assert await _session_totals(session, session_id) is not None
        await session.execute(
            sa.delete(AgentSession).where(AgentSession.id == session_id)
        )
        await session.commit()
        assert await _session_totals(session, session_id) is None
        assert await _ledger_count(session, session_id) == 1


async def test_concurrent_root_and_child_direct_calls_never_cross_attribute(
    usage_db: async_sessionmaker[AsyncSession], recorder_uses_usage_db: None
) -> None:
    root_id = await _agent_session(usage_db)
    child_a_id = await _agent_session(usage_db)
    child_b_id = await _agent_session(usage_db)
    catalog_id = await _priced_catalog(usage_db)
    expected_tokens = {root_id: (20, 10), child_a_id: (100, 40), child_b_id: (15, 5)}
    tokens = {
        sid: mint_llm_token(
            workspace_id=_WORKSPACE_ID,
            organization_id=_ORGANIZATION_ID,
            session_id=sid,
            model="direct-model",
            provider="openai",
            usage=LLMUsageClaim(agent_preset_id=uuid.uuid4()),
        )
        for sid in expected_tokens
    }
    overlap = asyncio.Barrier(len(expected_tokens))

    async def respond(request: httpx.Request) -> httpx.Response:
        sid = uuid.UUID(orjson.loads(request.content)["messages"][0]["content"])
        await overlap.wait()
        prompt_tokens, completion_tokens = expected_tokens[sid]
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            content=orjson.dumps(
                {
                    "choices": [],
                    "usage": {
                        "prompt_tokens": prompt_tokens,
                        "completion_tokens": completion_tokens,
                    },
                }
            ),
        )

    with TemporaryDirectory() as socket_dir:
        socket_path = Path(socket_dir) / "llm.sock"
        proxy = LLMSocketProxy(
            socket_path=socket_path,
            routing_plan=LLMRoutingPlan(
                managed_route=LLMRoute(
                    base_url="http://litellm:4000",
                    model_provider="openai",
                    mode="managed",
                ),
                direct_routes={
                    "direct-model": LLMRoute(
                        base_url="https://provider.example",
                        model_provider="openai",
                        catalog_id=catalog_id,
                    )
                },
            ),
            usage_recorder=LLMUsageRecorder(
                LLMUsageAttribution(
                    session_id=root_id,
                    workspace_id=_WORKSPACE_ID,
                    organization_id=_ORGANIZATION_ID,
                ),
                subagent_presets={},
            ),
        )
        await proxy.start()
        try:
            async with (
                httpx.AsyncClient(
                    transport=httpx.MockTransport(respond)
                ) as upstream_client,
                httpx.AsyncClient(
                    transport=httpx.AsyncHTTPTransport(uds=str(socket_path))
                ) as runtime_client,
            ):
                proxy._client = upstream_client
                proxy._direct_client = upstream_client
                responses = await asyncio.gather(
                    *(
                        runtime_client.post(
                            "http://localhost/v1/chat/completions",
                            headers={"Authorization": f"Bearer {token}"},
                            json={
                                "model": "direct-model",
                                "messages": [{"role": "user", "content": str(sid)}],
                            },
                        )
                        for sid, token in tokens.items()
                    )
                )
                assert all(resp.status_code == 200 for resp in responses)
        finally:
            await proxy.stop()

    async with usage_db() as session:
        for sid, (inp, out) in expected_tokens.items():
            assert await _ledger_count(session, sid) == 1
            expected_cost = Decimal("0.000001") * inp + Decimal("0.000002") * out
            assert await _session_totals(session, sid) == (
                inp,
                out,
                0,
                0,
                expected_cost,
            )
