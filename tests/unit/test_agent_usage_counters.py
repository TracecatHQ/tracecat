"""Agent usage pending-queue rollup, idempotent retries, and concurrent worker tests."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, date, datetime
from decimal import Decimal

import asyncpg
import pytest
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql.asyncpg import AsyncAdapt_asyncpg_dbapi
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.unit.agent_usage_fixtures import SeededUsageTenant, seed_usage_tenant
from tracecat.agent.preset.types import AgentPresetVersionRef
from tracecat.agent.usage import rollup as rollup_mod
from tracecat.agent.usage import service as usage_service
from tracecat.agent.usage.enums import AgentUsageScope
from tracecat.agent.usage.rollup import (
    drain_usage_pending,
    rollup_usage_pending_batch,
)
from tracecat.agent.usage.service import AgentUsageService, record_llm_usage
from tracecat.agent.usage.types import (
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
    AgentUsagePending,
)
from tracecat.identifiers import InternalServiceID

pytestmark = pytest.mark.anyio
pytest_plugins = ["tests.unit.agent_usage_fixtures"]


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """No MinIO needed."""
    yield


@pytest.fixture
async def counter_db(
    db: None, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[SeededUsageTenant]:
    """Isolated tenant + priced catalog on the test database."""
    del db
    async with seed_usage_tenant(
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


async def _pending_count(session: AsyncSession, org_id: uuid.UUID) -> int:
    """Queued ledger rows of one organization, joined through the ledger."""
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
        .where(AgentUsageEvent.organization_id == org_id)
    )
    return int(count or 0)


async def test_subagent_ledger_keeps_child_attribution_while_counters_roll_up_to_root(
    counter_db: SeededUsageTenant,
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
    await drain_usage_pending()

    async with sessions() as session:
        assert await _pending_count(session, org_id) == 0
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
        assert (AgentUsageScope.AGENT_PRESET.value, child_preset_id) not in by_scope
        assert (AgentUsageScope.SESSION.value, child_session_id) not in by_scope

        expected_cost = sum((e.cost_usd or Decimal(0) for e in events), Decimal(0))
        for scope_key in (
            (AgentUsageScope.ORGANIZATION.value, org_id),
            (AgentUsageScope.CREDENTIAL.value, credential_id),
            (AgentUsageScope.WORKSPACE.value, ws_id),
            (AgentUsageScope.AGENT_PRESET.value, root_preset_id),
            (AgentUsageScope.SESSION.value, root_session_id),
        ):
            counter = by_scope[scope_key]
            assert counter.input_tokens == 3000
            assert counter.output_tokens == 1500
            assert counter.cost_usd == expected_cost
            assert counter.call_count == 2
            assert counter.unpriced_call_count == 0


async def test_sixteen_concurrent_sessions_against_shared_org_and_credential_counters(
    counter_db: SeededUsageTenant,
    monkeypatch: pytest.MonkeyPatch,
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
    monkeypatch.setattr(rollup_mod, "DEFAULT_BATCH_SIZE", 17)

    async def rollup_worker() -> int:
        folded = 0
        while True:
            async with sessions() as db_session:
                count = await rollup_usage_pending_batch(db_session)
                await db_session.commit()
            folded += count
            if count == 0:
                return folded

    worker_counts = await asyncio.gather(rollup_worker(), rollup_worker())
    assert sum(worker_counts) == total_calls

    async with sessions() as session:
        assert await _pending_count(session, org_id) == 0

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
            (AgentUsageScope.ORGANIZATION.value, org_id),
            (AgentUsageScope.CREDENTIAL.value, credential_id),
            (AgentUsageScope.WORKSPACE.value, ws_id),
            (AgentUsageScope.AGENT_PRESET.value, preset_id),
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


async def test_failed_rollup_transaction_leaves_pending_and_counters_unchanged(
    counter_db: SeededUsageTenant,
) -> None:
    """A rolled-back rollup transaction keeps rows queued and leaves counters untouched."""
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
            folded = await rollup_usage_pending_batch(session)
            assert folded == 1
            raise RuntimeError("simulated crash before commit")

    async with sessions() as session:
        pending_count = await _pending_count(session, org_id)
        counter_count = await session.scalar(
            sa.select(sa.func.count())
            .select_from(AgentUsageCounter)
            .where(AgentUsageCounter.organization_id == org_id)
        )
        assert pending_count == 1
        assert counter_count == 0

    await drain_usage_pending()
    async with sessions() as session:
        assert await _pending_count(session, org_id) == 0
        counter = await session.scalar(
            sa.select(AgentUsageCounter).where(
                AgentUsageCounter.organization_id == org_id,
                AgentUsageCounter.scope_type == AgentUsageScope.ORGANIZATION.value,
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
        (asyncpg.LockNotAvailableError, True),
        (asyncpg.DeadlockDetectedError, True),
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
    counter_db: SeededUsageTenant,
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

    await drain_usage_pending()

    async with sessions() as session:
        assert await _pending_count(session, org_id) == 0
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
                AgentUsageCounter.scope_type == AgentUsageScope.ORGANIZATION.value,
                AgentUsageCounter.scope_id == org_id,
            )
        )
        assert counter is not None
        assert counter.call_count == 1
        assert counter.input_tokens == 500
        assert counter.output_tokens == 200


async def test_old_pod_call_on_a_missing_session_never_charges_the_subagent_preset(
    counter_db: SeededUsageTenant,
) -> None:
    """An old-pod token for a missing session leaves the subagent's preset counter unset."""
    sessions, org_id, ws_id, catalog_id = (
        counter_db.sessions,
        counter_db.org_id,
        counter_db.ws1_id,
        counter_db.priced_catalog_id,
    )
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
    await drain_usage_pending()

    async with sessions() as session:
        subagent_counter = await session.scalar(
            sa.select(AgentUsageCounter).where(
                AgentUsageCounter.organization_id == org_id,
                AgentUsageCounter.scope_type == AgentUsageScope.AGENT_PRESET.value,
                AgentUsageCounter.scope_id == subagent_preset_id,
            )
        )
        assert subagent_counter is None


@pytest.mark.parametrize(
    (
        "target_session",
        "explicit_root",
        "use_subagent_preset",
        "with_credential",
        "event_ts",
        "expected_month",
    ),
    [
        pytest.param(
            "root",
            True,
            False,
            True,
            datetime(2026, 11, 30, 23, 59, 59, tzinfo=UTC),
            date(2026, 11, 1),
            id="new-pod-with-credential-nov",
        ),
        pytest.param(
            "root",
            True,
            True,
            True,
            datetime(2026, 12, 1, 0, 0, 1, tzinfo=UTC),
            date(2026, 12, 1),
            id="new-pod-inline-subagent-dec",
        ),
        pytest.param(
            "root",
            False,
            True,
            False,
            datetime(2026, 12, 1, 0, 0, 1, tzinfo=UTC),
            date(2026, 12, 1),
            id="old-pod-inline-subagent-dec",
        ),
        pytest.param(
            "child",
            False,
            True,
            False,
            datetime(2026, 12, 1, 0, 0, 1, tzinfo=UTC),
            date(2026, 12, 1),
            id="old-pod-spawned-child-dec",
        ),
    ],
)
async def test_rollup_scope_matrix(
    usage_env: SeededUsageTenant,
    target_session: str,
    explicit_root: bool,
    use_subagent_preset: bool,
    with_credential: bool,
    event_ts: datetime,
    expected_month: date,
) -> None:
    """The rollup attributes new-pod, old-pod, inline-subagent, credential, and month-boundary calls to root scopes."""
    sessions = usage_env.sessions
    org_id = usage_env.org_id
    ws1_id = usage_env.ws1_id
    priced_id = usage_env.priced_catalog_id
    preset_id = usage_env.preset_id
    root_session_id = usage_env.root_session_id
    child_session_id = usage_env.child_session_id

    subagent_preset_id = uuid.uuid4()
    credential_id = uuid.uuid4() if with_credential else None
    session_id = root_session_id if target_session == "root" else child_session_id

    async with sessions() as session:
        await session.execute(
            sa.update(AgentSession)
            .where(AgentSession.id == root_session_id)
            .values(agent_preset_id=preset_id)
        )
        await session.commit()

    await record_llm_usage(
        LLMUsageAttribution(
            session_id=session_id,
            workspace_id=ws1_id,
            organization_id=org_id,
            agent_preset_id=subagent_preset_id if use_subagent_preset else preset_id,
            root_session_id=root_session_id if explicit_root else None,
            root_preset_id=preset_id if explicit_root else None,
        ),
        service_id="tracecat-llm-gateway",
        target=LLMCallTarget(
            model_provider="anthropic",
            model_name="claude-priced",
            catalog_id=priced_id,
            credential_id=credential_id,
        ),
        usage=LLMUsage(input_tokens=100, output_tokens=50),
        call_id=uuid.uuid4(),
        created_at=event_ts,
    )
    await drain_usage_pending()

    async with sessions() as session:
        ledger_row = await session.scalar(
            sa.select(AgentUsageEvent).where(AgentUsageEvent.organization_id == org_id)
        )
        assert ledger_row is not None
        assert ledger_row.root_session_id == root_session_id
        assert ledger_row.root_preset_id == preset_id

        rows = (
            await session.scalars(
                sa.select(AgentUsageCounter).where(
                    AgentUsageCounter.organization_id == org_id
                )
            )
        ).all()
        assert not any(r.scope_id == subagent_preset_id for r in rows)
        assert not any(
            r.scope_type == AgentUsageScope.SESSION.value
            and r.scope_id == child_session_id
            for r in rows
        )
        by_scope = {(r.scope_type, r.scope_id): r for r in rows}
        expected_scopes: list[tuple[str, uuid.UUID, uuid.UUID | None]] = [
            (AgentUsageScope.ORGANIZATION.value, org_id, None),
            (AgentUsageScope.WORKSPACE.value, ws1_id, ws1_id),
            (AgentUsageScope.SESSION.value, root_session_id, ws1_id),
            (AgentUsageScope.AGENT_PRESET.value, preset_id, ws1_id),
        ]
        if credential_id is not None:
            expected_scopes.append(
                (AgentUsageScope.CREDENTIAL.value, credential_id, None)
            )
        assert set(by_scope) == {(st, sid) for st, sid, _ in expected_scopes}
        for scope_type, scope_id, expected_ws in expected_scopes:
            row = by_scope[(scope_type, scope_id)]
            assert row.cost_usd == Decimal("0.20")
            assert row.input_tokens + row.output_tokens == 150
            assert row.call_count == 1
            assert row.workspace_id == expected_ws
            assert row.period_start == expected_month


async def test_drain_usage_pending_consumes_rows_and_emits_post_commit_lag(
    counter_db: SeededUsageTenant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Draining queued rows adds them to counters and emits lag 0 after commit."""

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

    batches: list[int] = []
    lags: list[float] = []
    monkeypatch.setattr(rollup_mod, "record_usage_rollup_batch", batches.append)
    monkeypatch.setattr(rollup_mod, "record_usage_rollup_lag", lags.append)

    await drain_usage_pending()
    assert batches == [2]
    assert lags == [0.0]

    async with sessions() as session:
        assert await _pending_count(session, org_id) == 0
        counter = await session.scalar(
            sa.select(AgentUsageCounter).where(
                AgentUsageCounter.organization_id == org_id,
                AgentUsageCounter.scope_type == AgentUsageScope.ORGANIZATION.value,
                AgentUsageCounter.scope_id == org_id,
            )
        )
        assert counter is not None
        assert counter.call_count == 2
        assert counter.input_tokens == 300
        assert counter.output_tokens == 100
