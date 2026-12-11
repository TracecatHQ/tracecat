"""Atomic usage counter updates, subagent routing, and 16-session concurrency test."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from decimal import Decimal

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG
from tracecat.agent.preset.types import AgentPresetVersionRef
from tracecat.agent.usage.enums import AgentBudgetScope
from tracecat.agent.usage.service import AgentUsageService, record_llm_usage
from tracecat.agent.usage.types import LLMCallTarget, LLMUsage, LLMUsageAttribution
from tracecat.auth.types import Role
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.db.models import (
    AgentCatalog,
    AgentSession,
    AgentSessionUsage,
    AgentUsageCounter,
    AgentUsageEvent,
    Organization,
    Workspace,
)

pytestmark = pytest.mark.anyio


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """No MinIO needed."""
    yield


@pytest.fixture
async def counter_db(
    db: None, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[
    tuple[async_sessionmaker[AsyncSession], uuid.UUID, uuid.UUID, uuid.UUID]
]:
    """Isolated tenant + priced catalog on the test database."""
    del db
    org_id = uuid.uuid4()
    ws_id = uuid.uuid4()
    engine = create_async_engine(TEST_DB_CONFIG.test_url, poolclass=NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(
        "tracecat.service.get_async_session_context_manager", lambda: sessions()
    )
    try:
        async with sessions() as session:
            session.add(
                Organization(
                    id=org_id,
                    name="Counter test org",
                    slug=f"counter-test-{org_id.hex[:8]}",
                )
            )
            await session.flush()
            session.add(
                Workspace(
                    id=ws_id,
                    name="counter-test-ws",
                    organization_id=org_id,
                )
            )
            catalog = AgentCatalog(
                organization_id=org_id,
                model_provider="anthropic",
                model_name="claude-test",
                model_metadata={
                    "input_cost_per_token": 0.000003,
                    "output_cost_per_token": 0.000015,
                    "cache_read_input_token_cost": 0.0000003,
                    "cache_creation_input_token_cost": 0.00000375,
                },
            )
            session.add(catalog)
            await session.commit()
            catalog_id = catalog.id
        yield sessions, org_id, ws_id, catalog_id
    finally:
        async with sessions() as session:
            await session.execute(sa.delete(Workspace).where(Workspace.id == ws_id))
            await session.execute(
                sa.delete(Organization).where(Organization.id == org_id)
            )
            await session.commit()
        await engine.dispose()


async def _create_session(
    sessions: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    *,
    spawned_by_session_id: uuid.UUID | None = None,
) -> uuid.UUID:
    async with sessions() as session:
        row = AgentSession(
            title="Counter test session",
            workspace_id=workspace_id,
            entity_type="workflow",
            entity_id=uuid.uuid4(),
            spawned_by_session_id=spawned_by_session_id,
        )
        session.add(row)
        await session.commit()
        return row.id


async def test_subagent_ledger_keeps_child_attribution_while_counters_roll_up_to_root(
    counter_db: tuple[
        async_sessionmaker[AsyncSession], uuid.UUID, uuid.UUID, uuid.UUID
    ],
) -> None:
    """Subagent ledger rows record child session & preset, while counters charge root."""
    sessions, org_id, ws_id, catalog_id = counter_db
    root_session_id = await _create_session(sessions, ws_id)
    child_session_id = await _create_session(
        sessions, ws_id, spawned_by_session_id=root_session_id
    )
    root_preset_id = uuid.uuid4()
    child_preset_id = uuid.uuid4()
    child_preset_ver_id = uuid.uuid4()
    credential_id = uuid.uuid4()

    # Record a root call and a subagent call.
    await record_llm_usage(
        LLMUsageAttribution(
            session_id=root_session_id,
            workspace_id=ws_id,
            organization_id=org_id,
            agent_preset_id=root_preset_id,
            root_session_id=root_session_id,
            root_preset_id=root_preset_id,
            credential_id=credential_id,
        ),
        service_id="tracecat-llm-gateway",
        target=LLMCallTarget(
            model_provider="anthropic",
            model_name="claude-test",
            catalog_id=catalog_id,
            credential_id=credential_id,
        ),
        usage=LLMUsage(input_tokens=1000, output_tokens=500),
    )
    await record_llm_usage(
        LLMUsageAttribution(
            session_id=child_session_id,
            workspace_id=ws_id,
            organization_id=org_id,
            agent_preset_id=root_preset_id,
            root_session_id=root_session_id,
            root_preset_id=root_preset_id,
            credential_id=credential_id,
        ),
        service_id="tracecat-agent-executor",
        target=LLMCallTarget(
            model_provider="anthropic",
            model_name="claude-test",
            catalog_id=catalog_id,
            subagent_preset=AgentPresetVersionRef(
                preset_id=child_preset_id, preset_version_id=child_preset_ver_id
            ),
            credential_id=credential_id,
        ),
        usage=LLMUsage(input_tokens=2000, output_tokens=1000),
    )

    async with sessions() as session:
        events = (
            await session.scalars(
                sa.select(AgentUsageEvent)
                .where(AgentUsageEvent.organization_id == org_id)
                .order_by(AgentUsageEvent.seq)
            )
        ).all()
        assert len(events) == 2
        assert events[0].session_id == root_session_id
        assert events[0].root_session_id == root_session_id
        assert events[0].agent_preset_id == root_preset_id
        assert events[0].credential_id == credential_id
        assert events[1].session_id == child_session_id
        assert events[1].root_session_id == root_session_id
        assert events[1].agent_preset_id == child_preset_id
        assert events[1].credential_id == credential_id

        # Each session has its own agent_session_usage row.
        root_usage = await session.get(AgentSessionUsage, root_session_id)
        child_usage = await session.get(AgentSessionUsage, child_session_id)
        assert root_usage is not None and root_usage.input_tokens == 1000
        assert child_usage is not None and child_usage.input_tokens == 2000

        # Counters cover org, credential, workspace, root preset, and root session ONLY.
        counters = (
            await session.scalars(
                sa.select(AgentUsageCounter).where(
                    AgentUsageCounter.organization_id == org_id
                )
            )
        ).all()
        by_scope = {(c.scope_type, c.scope_id): c for c in counters}
        assert (AgentBudgetScope.AGENT_PRESET.value, child_preset_id) not in by_scope
        assert (AgentBudgetScope.SESSION.value, child_session_id) not in by_scope

        expected_cost = sum((e.cost_usd or Decimal(0) for e in events), Decimal(0))
        for scope_key in (
            (AgentBudgetScope.ORGANIZATION.value, org_id),
            (AgentBudgetScope.CREDENTIAL.value, credential_id),
            (AgentBudgetScope.WORKSPACE.value, ws_id),
            (AgentBudgetScope.AGENT_PRESET.value, root_preset_id),
            (AgentBudgetScope.SESSION.value, root_session_id),
        ):
            counter = by_scope[scope_key]
            assert counter.input_tokens == 3000
            assert counter.output_tokens == 1500
            assert counter.cost_usd == expected_cost
            assert counter.call_count == 2
            assert counter.unpriced_call_count == 0


async def test_sixteen_concurrent_sessions_against_shared_org_and_credential_counters(
    counter_db: tuple[
        async_sessionmaker[AsyncSession], uuid.UUID, uuid.UUID, uuid.UUID
    ],
) -> None:
    """16 concurrent sessions spending against one org and one credential counter.

    Verifies zero deadlocks, zero statement timeouts, and exact conservation
    between ``agent_usage_counter`` and ``SUM(agent_usage_event)``.
    """
    sessions, org_id, ws_id, catalog_id = counter_db
    credential_id = uuid.uuid4()
    preset_id = uuid.uuid4()
    num_sessions = 16
    calls_per_session = 8

    session_ids = [await _create_session(sessions, ws_id) for _ in range(num_sessions)]
    latencies_ms: list[float] = []
    errors: list[Exception] = []

    role = Role(
        type="service",
        user_id=None,
        service_id="tracecat-llm-gateway",
        workspace_id=ws_id,
        organization_id=org_id,
        scopes=SERVICE_PRINCIPAL_SCOPES["tracecat-llm-gateway"],
    )

    async def spend_loop(sess_id: uuid.UUID, worker_idx: int) -> None:
        for step in range(calls_per_session):
            t0 = time.perf_counter()
            try:
                async with sessions() as db_session:
                    svc = AgentUsageService(db_session, role=role)
                    await svc.add_llm_call(
                        LLMUsageAttribution(
                            session_id=sess_id,
                            workspace_id=ws_id,
                            organization_id=org_id,
                            agent_preset_id=preset_id,
                            root_session_id=sess_id,
                            root_preset_id=preset_id,
                            credential_id=credential_id,
                        ),
                        service_id="tracecat-llm-gateway",
                        target=LLMCallTarget(
                            model_provider="anthropic",
                            model_name="claude-test",
                            catalog_id=catalog_id,
                            credential_id=credential_id,
                        ),
                        usage=LLMUsage(
                            input_tokens=100 + worker_idx,
                            output_tokens=50 + step,
                            cache_read_tokens=20,
                            cache_write_tokens=10,
                        ),
                    )
                    await db_session.commit()
            except Exception as exc:
                errors.append(exc)
                raise
            finally:
                latencies_ms.append((time.perf_counter() - t0) * 1000)

    t_start = time.perf_counter()
    await asyncio.gather(*(spend_loop(sid, idx) for idx, sid in enumerate(session_ids)))
    wall_ms = (time.perf_counter() - t_start) * 1000

    assert errors == []
    latencies_ms.sort()
    total_calls = num_sessions * calls_per_session
    assert len(latencies_ms) == total_calls
    p50 = latencies_ms[len(latencies_ms) // 2]
    p95 = latencies_ms[int(len(latencies_ms) * 0.95)]
    p99 = latencies_ms[int(len(latencies_ms) * 0.99)]
    max_ms = latencies_ms[-1]
    print(
        f"\n[16-session counter benchmark] calls={total_calls} wall={wall_ms:.1f}ms "
        f"p50={p50:.1f}ms p95={p95:.1f}ms p99={p99:.1f}ms max={max_ms:.1f}ms"
    )

    async with sessions() as session:
        ledger_row = (
            await session.execute(
                sa.select(
                    sa.func.count(),
                    sa.func.sum(AgentUsageEvent.input_tokens),
                    sa.func.sum(AgentUsageEvent.output_tokens),
                    sa.func.sum(AgentUsageEvent.cache_read_tokens),
                    sa.func.sum(AgentUsageEvent.cache_write_tokens),
                    sa.func.sum(AgentUsageEvent.cost_usd),
                ).where(AgentUsageEvent.organization_id == org_id)
            )
        ).one()
        (
            ledger_calls,
            ledger_in,
            ledger_out,
            ledger_cr,
            ledger_cw,
            ledger_cost,
        ) = ledger_row
        assert ledger_calls == total_calls

        for scope_type, scope_id in (
            (AgentBudgetScope.ORGANIZATION.value, org_id),
            (AgentBudgetScope.CREDENTIAL.value, credential_id),
            (AgentBudgetScope.WORKSPACE.value, ws_id),
            (AgentBudgetScope.AGENT_PRESET.value, preset_id),
        ):
            counter_row = (
                await session.execute(
                    sa.select(
                        sa.func.sum(AgentUsageCounter.call_count),
                        sa.func.sum(AgentUsageCounter.input_tokens),
                        sa.func.sum(AgentUsageCounter.output_tokens),
                        sa.func.sum(AgentUsageCounter.cache_read_tokens),
                        sa.func.sum(AgentUsageCounter.cache_write_tokens),
                        sa.func.sum(AgentUsageCounter.cost_usd),
                    ).where(
                        AgentUsageCounter.organization_id == org_id,
                        AgentUsageCounter.scope_type == scope_type,
                        AgentUsageCounter.scope_id == scope_id,
                    )
                )
            ).one()
            assert counter_row == (
                ledger_calls,
                ledger_in,
                ledger_out,
                ledger_cr,
                ledger_cw,
                ledger_cost,
            )
