"""Agent usage outbox rollup, idempotent retries, and concurrent worker tests."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from decimal import Decimal

import asyncpg
import pytest
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql.asyncpg import AsyncAdapt_asyncpg_dbapi
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.unit.agent_budget_fixtures import SeededBudgetTenant, seed_budget_tenant
from tracecat.agent.preset.types import AgentPresetVersionRef
from tracecat.agent.usage import service as usage_service
from tracecat.agent.usage.enums import AgentBudgetScope
from tracecat.agent.usage.rollup import (
    drain_usage_outbox,
    rollup_usage_outbox_batch,
)
from tracecat.agent.usage.service import AgentUsageService, record_llm_usage
from tracecat.agent.usage.types import (
    BudgetScopes,
    LLMCallTarget,
    LLMUsage,
    LLMUsageAttribution,
)
from tracecat.auth.types import Role
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.db.models import (
    AgentSession,
    AgentSessionUsage,
    AgentUsageCounter,
    AgentUsageEvent,
    AgentUsageOutbox,
)
from tracecat.identifiers import InternalServiceID

pytestmark = pytest.mark.anyio


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """No MinIO needed."""
    yield


@pytest.fixture
async def counter_db(
    db: None, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[SeededBudgetTenant]:
    """Isolated tenant + priced catalog on the test database."""
    del db
    async with seed_budget_tenant(
        monkeypatch,
        priced_rates={
            "input_cost_per_token": 0.000003,
            "output_cost_per_token": 0.000015,
            "cache_read_input_token_cost": 0.0000003,
            "cache_creation_input_token_cost": 0.00000375,
        },
    ) as tenant:
        yield tenant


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
    counter_db: SeededBudgetTenant,
) -> None:
    """Subagent ledger rows record child session & preset, while counters charge root."""
    sessions, org_id, ws_id, catalog_id = (
        counter_db.sessions,
        counter_db.org_id,
        counter_db.ws1_id,
        counter_db.priced_catalog_id,
    )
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
        ),
        service_id="tracecat-llm-gateway",
        target=LLMCallTarget(
            model_provider="anthropic",
            model_name="claude-test",
            catalog_id=catalog_id,
            credential_id=credential_id,
        ),
        usage=LLMUsage(input_tokens=1000, output_tokens=500),
        call_id=uuid.uuid4(),
        created_at=datetime.now(UTC),
    )
    await record_llm_usage(
        LLMUsageAttribution(
            session_id=child_session_id,
            workspace_id=ws_id,
            organization_id=org_id,
            agent_preset_id=root_preset_id,
            root_session_id=root_session_id,
            root_preset_id=root_preset_id,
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
        call_id=uuid.uuid4(),
        created_at=datetime.now(UTC),
    )
    stats = await drain_usage_outbox()
    assert stats.rows == 2
    assert stats.lag_seconds == 0.0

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
    counter_db: SeededBudgetTenant,
) -> None:
    """16 concurrent sessions spending against one org and one credential counter.

    Verifies zero deadlocks, zero statement timeouts, and exact conservation
    between ``agent_usage_counter`` and ``SUM(agent_usage_event)``.
    """
    sessions, org_id, ws_id, catalog_id = (
        counter_db.sessions,
        counter_db.org_id,
        counter_db.ws1_id,
        counter_db.priced_catalog_id,
    )
    credential_id = uuid.uuid4()
    preset_id = uuid.uuid4()
    num_sessions = 16
    calls_per_session = 8

    session_ids = [await _create_session(sessions, ws_id) for _ in range(num_sessions)]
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
                        call_id=uuid.uuid4(),
                        created_at=datetime.now(UTC),
                    )
                    await db_session.commit()
            except Exception as exc:
                errors.append(exc)
                raise

    await asyncio.gather(*(spend_loop(sid, idx) for idx, sid in enumerate(session_ids)))

    assert errors == []
    total_calls = num_sessions * calls_per_session

    # Two concurrent rollup workers claim disjoint SKIP LOCKED batches and count each row once.
    async def rollup_worker() -> int:
        folded = 0
        while True:
            async with sessions() as db_session:
                count = await rollup_usage_outbox_batch(db_session, batch_size=17)
                await db_session.commit()
            folded += count
            if count == 0:
                return folded

    worker_counts = await asyncio.gather(rollup_worker(), rollup_worker())
    assert sum(worker_counts) == total_calls

    async with sessions() as session:
        remaining = await session.scalar(
            sa.select(sa.func.count())
            .select_from(AgentUsageOutbox)
            .where(AgentUsageOutbox.organization_id == org_id)
        )
        assert remaining == 0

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


async def test_failed_rollup_transaction_leaves_outbox_and_counters_unchanged(
    counter_db: SeededBudgetTenant,
) -> None:
    """A rolled-back rollup transaction keeps rows in the outbox and leaves counters untouched."""
    sessions, org_id, ws_id, catalog_id = (
        counter_db.sessions,
        counter_db.org_id,
        counter_db.ws1_id,
        counter_db.priced_catalog_id,
    )
    root_session_id = await _create_session(sessions, ws_id)

    await record_llm_usage(
        LLMUsageAttribution(
            session_id=root_session_id,
            workspace_id=ws_id,
            organization_id=org_id,
            root_session_id=root_session_id,
        ),
        service_id="tracecat-llm-gateway",
        target=LLMCallTarget(
            model_provider="anthropic",
            model_name="claude-test",
            catalog_id=catalog_id,
        ),
        usage=LLMUsage(input_tokens=400, output_tokens=100),
        call_id=uuid.uuid4(),
        created_at=datetime.now(UTC),
    )

    with pytest.raises(RuntimeError, match="simulated crash before commit"):
        async with sessions() as session:
            folded = await rollup_usage_outbox_batch(session)
            assert folded == 1
            raise RuntimeError("simulated crash before commit")

    async with sessions() as session:
        outbox_count = await session.scalar(
            sa.select(sa.func.count())
            .select_from(AgentUsageOutbox)
            .where(AgentUsageOutbox.organization_id == org_id)
        )
        counter_count = await session.scalar(
            sa.select(sa.func.count())
            .select_from(AgentUsageCounter)
            .where(AgentUsageCounter.organization_id == org_id)
        )
        assert outbox_count == 1
        assert counter_count == 0

    stats = await drain_usage_outbox()
    assert stats.rows == 1
    async with sessions() as session:
        counter = await session.scalar(
            sa.select(AgentUsageCounter).where(
                AgentUsageCounter.organization_id == org_id,
                AgentUsageCounter.scope_type == AgentBudgetScope.ORGANIZATION.value,
                AgentUsageCounter.scope_id == org_id,
            )
        )
        assert counter is not None
        assert counter.input_tokens == 400
        assert counter.output_tokens == 100
        assert counter.call_count == 1


def _wrap_asyncpg_adapter_error(err: BaseException) -> BaseException:
    """Wrap an asyncpg server error the same way SQLAlchemy's asyncpg dialect does."""
    dbapi = AsyncAdapt_asyncpg_dbapi(asyncpg)
    for base in type(err).__mro__:
        if base in dbapi._asyncpg_error_translate:
            adapted = dbapi._asyncpg_error_translate[base](f"{type(err)}: {err}")
            try:
                raise adapted from err
            except Exception as exc:
                return DBAPIError.instance(
                    "SELECT 1", {}, exc, AsyncAdapt_asyncpg_dbapi.Error, ismulti=False
                )
    return err


@pytest.mark.parametrize(
    ("error_cls", "expected_retry"),
    [
        (asyncpg.ReadOnlySQLTransactionError, True),
        (asyncpg.QueryCanceledError, True),
        (asyncpg.DeadlockDetectedError, True),
        (asyncpg.SerializationError, True),
        (asyncpg.LockNotAvailableError, True),
        (asyncpg.InsufficientResourcesError, True),
        (asyncpg.UniqueViolationError, False),
    ],
)
def test_transient_usage_write_classifier_unwraps_asyncpg_adapter_cause(
    error_cls: type[Exception],
    expected_retry: bool,
) -> None:
    """Adapter-wrapped asyncpg errors at ``exc.orig.__cause__`` classify accurately."""
    wrapped = _wrap_asyncpg_adapter_error(error_cls("simulated pg error"))
    assert usage_service._is_transient_usage_write_error(wrapped) is expected_retry


async def test_retried_usage_write_with_same_call_id_records_once_and_recovers_transient_error(
    counter_db: SeededBudgetTenant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Transient write errors retry with backoff, and duplicate (call_id, created_at) writes record once."""
    sessions, org_id, ws_id, catalog_id = (
        counter_db.sessions,
        counter_db.org_id,
        counter_db.ws1_id,
        counter_db.priced_catalog_id,
    )
    root_session_id = await _create_session(sessions, ws_id)
    call_id = uuid.uuid4()
    stamped_at = datetime.now(UTC)
    attribution = LLMUsageAttribution(
        session_id=root_session_id,
        workspace_id=ws_id,
        organization_id=org_id,
        root_session_id=root_session_id,
    )
    target = LLMCallTarget(
        model_provider="anthropic",
        model_name="claude-test",
        catalog_id=catalog_id,
    )
    usage = LLMUsage(input_tokens=500, output_tokens=200)

    monkeypatch.setattr(usage_service, "_RECORD_RETRY_BASE_SECONDS", 0.001)
    real_add = AgentUsageService.add_llm_call
    attempts = 0

    async def fail_once_before_insert(
        self: AgentUsageService,
        attr: LLMUsageAttribution,
        *,
        service_id: InternalServiceID,
        target: LLMCallTarget,
        usage: LLMUsage,
        call_id: uuid.UUID,
        created_at: datetime,
    ) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise _wrap_asyncpg_adapter_error(
                asyncpg.ReadOnlySQLTransactionError("failover read-only")
            )
        await real_add(
            self,
            attr,
            service_id=service_id,
            target=target,
            usage=usage,
            call_id=call_id,
            created_at=created_at,
        )

    monkeypatch.setattr(AgentUsageService, "add_llm_call", fail_once_before_insert)

    await record_llm_usage(
        attribution,
        service_id="tracecat-llm-gateway",
        target=target,
        usage=usage,
        call_id=call_id,
        created_at=stamped_at,
    )
    assert attempts == 2

    # Replay the exact same (call_id, created_at): ON CONFLICT DO NOTHING must write 0 rows.
    monkeypatch.setattr(AgentUsageService, "add_llm_call", real_add)
    await record_llm_usage(
        attribution,
        service_id="tracecat-llm-gateway",
        target=target,
        usage=usage,
        call_id=call_id,
        created_at=stamped_at,
    )

    stats = await drain_usage_outbox()
    assert stats.rows == 1

    async with sessions() as session:
        event_count = await session.scalar(
            sa.select(sa.func.count())
            .select_from(AgentUsageEvent)
            .where(AgentUsageEvent.organization_id == org_id)
        )
        assert event_count == 1
        session_usage = await session.get(AgentSessionUsage, root_session_id)
        assert session_usage is not None
        assert session_usage.input_tokens == 500
        assert session_usage.output_tokens == 200
        counter = await session.scalar(
            sa.select(AgentUsageCounter).where(
                AgentUsageCounter.organization_id == org_id,
                AgentUsageCounter.scope_type == AgentBudgetScope.ORGANIZATION.value,
                AgentUsageCounter.scope_id == org_id,
            )
        )
        assert counter is not None
        assert counter.call_count == 1
        assert counter.input_tokens == 500
        assert counter.output_tokens == 200


async def test_rollup_scope_keys_match_budget_scopes_including_session(
    counter_db: SeededBudgetTenant,
) -> None:
    """Outbox rollup counter keys match ``BudgetScopes.scope_keys()`` (including SESSION),
    and a missing session under an old-pod token leaves the preset scope unset."""
    sessions, org_id, ws_id, catalog_id = (
        counter_db.sessions,
        counter_db.org_id,
        counter_db.ws1_id,
        counter_db.priced_catalog_id,
    )
    root_session_id = await _create_session(sessions, ws_id)
    root_preset_id = uuid.uuid4()
    credential_id = uuid.uuid4()

    attribution = LLMUsageAttribution(
        session_id=root_session_id,
        workspace_id=ws_id,
        organization_id=org_id,
        agent_preset_id=root_preset_id,
        root_session_id=root_session_id,
        root_preset_id=root_preset_id,
    )
    expected_keys = set(
        BudgetScopes.from_source(attribution, credential_id=credential_id).scope_keys()
    )
    assert (AgentBudgetScope.SESSION, root_session_id) in expected_keys

    await record_llm_usage(
        attribution,
        service_id="tracecat-llm-gateway",
        target=LLMCallTarget(
            model_provider="anthropic",
            model_name="claude-test",
            catalog_id=catalog_id,
            credential_id=credential_id,
        ),
        usage=LLMUsage(input_tokens=100, output_tokens=50),
        call_id=uuid.uuid4(),
        created_at=datetime.now(UTC),
    )
    await drain_usage_outbox()

    async with sessions() as session:
        counters = (
            await session.scalars(
                sa.select(AgentUsageCounter).where(
                    AgentUsageCounter.organization_id == org_id
                )
            )
        ).all()
        rolled_keys = {(AgentBudgetScope(c.scope_type), c.scope_id) for c in counters}
        assert rolled_keys == expected_keys

    # Old-pod token (root_session_id=None) targeting a missing session must NOT
    # attribute the subagent's preset to agent_usage_counter.
    missing_session_id = uuid.uuid4()
    subagent_preset_id = uuid.uuid4()
    await record_llm_usage(
        LLMUsageAttribution(
            session_id=missing_session_id,
            workspace_id=ws_id,
            organization_id=org_id,
            agent_preset_id=subagent_preset_id,
        ),
        service_id="tracecat-agent-executor",
        target=LLMCallTarget(
            model_provider="anthropic",
            model_name="claude-test",
            catalog_id=catalog_id,
            subagent_preset=AgentPresetVersionRef(
                preset_id=subagent_preset_id, preset_version_id=uuid.uuid4()
            ),
        ),
        usage=LLMUsage(input_tokens=50, output_tokens=25),
        call_id=uuid.uuid4(),
        created_at=datetime.now(UTC),
    )
    await drain_usage_outbox()

    async with sessions() as session:
        subagent_counter = await session.scalar(
            sa.select(AgentUsageCounter).where(
                AgentUsageCounter.organization_id == org_id,
                AgentUsageCounter.scope_type == AgentBudgetScope.AGENT_PRESET.value,
                AgentUsageCounter.scope_id == subagent_preset_id,
            )
        )
        assert subagent_counter is None


async def test_drain_usage_outbox_consumes_rows_and_emits_post_commit_lag(
    counter_db: SeededBudgetTenant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Draining real outbox rows folds them into counters and emits lag 0 after commit."""
    from tracecat.agent.usage import rollup as rollup_mod
    from tracecat.db.models import AgentUsageOutbox

    sessions, org_id, ws_id, catalog_id = (
        counter_db.sessions,
        counter_db.org_id,
        counter_db.ws1_id,
        counter_db.priced_catalog_id,
    )
    root_session_id = await _create_session(sessions, ws_id)
    for i in range(2):
        await record_llm_usage(
            LLMUsageAttribution(
                session_id=root_session_id,
                workspace_id=ws_id,
                organization_id=org_id,
                root_session_id=root_session_id,
            ),
            service_id="tracecat-llm-gateway",
            target=LLMCallTarget(
                model_provider="anthropic",
                model_name="claude-test",
                catalog_id=catalog_id,
            ),
            usage=LLMUsage(input_tokens=100 * (i + 1), output_tokens=50),
            call_id=uuid.uuid4(),
            created_at=datetime.now(UTC),
        )

    emitted: list[tuple[int, float]] = []

    def _capture_metric(*, rows: int, lag_seconds: float) -> None:
        emitted.append((rows, lag_seconds))

    monkeypatch.setattr(rollup_mod, "record_usage_outbox_rollup", _capture_metric)

    stats = await drain_usage_outbox()
    assert stats.rows == 2
    assert stats.lag_seconds == 0.0
    assert emitted == [(2, 0.0)]

    async with sessions() as session:
        remaining = await session.scalar(
            sa.select(sa.func.count())
            .select_from(AgentUsageOutbox)
            .where(AgentUsageOutbox.organization_id == org_id)
        )
        assert remaining == 0
        counter = await session.scalar(
            sa.select(AgentUsageCounter).where(
                AgentUsageCounter.organization_id == org_id,
                AgentUsageCounter.scope_type == AgentBudgetScope.ORGANIZATION.value,
                AgentUsageCounter.scope_id == org_id,
            )
        )
        assert counter is not None
        assert counter.call_count == 2
        assert counter.input_tokens == 300
        assert counter.output_tokens == 100
