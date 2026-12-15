"""Trigger emission receipt retention: batched deletes, singleton workflow, schedule."""

from __future__ import annotations

import asyncio
import dataclasses
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from temporalio import activity
from temporalio.client import (
    Client,
    ScheduleActionStartWorkflow,
    ScheduleAlreadyRunningError,
    ScheduleOverlapPolicy,
)
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import Worker

from tests.database import TEST_DB_CONFIG
from tracecat.background.sandbox import new_sandbox_runner
from tracecat.db.models import Organization, Trigger, TriggerEmissionReceipt, Workspace
from tracecat.triggers import receipt_retention as retention
from tracecat.triggers.receipt_retention import (
    MIN_RETENTION_BUFFER,
    RETENTION_SCHEDULE_ID,
    RETENTION_SCHEDULE_INTERVAL,
    RETENTION_WORKFLOW_ID,
    ReceiptRetentionReport,
    TriggerEmissionReceiptRetentionWorkflow,
    ensure_trigger_receipt_retention_schedule,
    prune_expired_trigger_emission_receipts,
    prune_trigger_emission_receipts_activity,
    receipt_admission_horizon,
    receipt_retention_period,
)

pytestmark = pytest.mark.anyio


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """No MinIO needed."""
    yield


@pytest.fixture(autouse=True)
def clean_redis_db() -> Iterator[None]:
    """No Redis needed."""
    yield


@pytest.fixture
def retention_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        retention.config, "TRACECAT__TRIGGER_EMISSION_RECEIPT_RETENTION_ENABLED", True
    )


@pytest.fixture
async def receipt_db(
    db: None,
) -> AsyncIterator[
    tuple[async_sessionmaker[AsyncSession], uuid.UUID, uuid.UUID, uuid.UUID]
]:
    """Sessions on the test database with a dedicated org, workspace, and trigger."""
    del db
    org_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    trigger_id = uuid.uuid4()
    engine = create_async_engine(TEST_DB_CONFIG.test_url, poolclass=NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as session:
            session.add(
                Organization(
                    id=org_id,
                    name="Receipt retention test org",
                    slug=f"receipt-retention-{org_id.hex[:8]}",
                )
            )
            await session.flush()
            session.add(
                Workspace(
                    id=workspace_id,
                    name="receipt-retention-test",
                    organization_id=org_id,
                )
            )
            await session.flush()
            session.add(
                Trigger(
                    id=trigger_id,
                    workspace_id=workspace_id,
                    kind="event_queue",
                    name="Receipts",
                )
            )
            await session.commit()
        yield sessions, org_id, workspace_id, trigger_id
    finally:
        async with sessions() as session:
            await session.execute(
                sa.delete(Workspace).where(Workspace.id == workspace_id)
            )
            await session.execute(
                sa.delete(Organization).where(Organization.id == org_id)
            )
            await session.commit()
        await engine.dispose()


def _session_factory(
    sessions: async_sessionmaker[AsyncSession],
):
    @asynccontextmanager
    async def factory() -> AsyncIterator[AsyncSession]:
        async with sessions() as session:
            yield session

    return factory


async def _insert_receipts(
    sessions: async_sessionmaker[AsyncSession],
    *,
    workspace_id: uuid.UUID,
    trigger_id: uuid.UUID,
    rows: list[tuple[str, datetime]],
) -> None:
    async with sessions() as session:
        session.add_all(
            [
                TriggerEmissionReceipt(
                    workspace_id=workspace_id,
                    trigger_id=trigger_id,
                    emission_key=key,
                    created_at=created_at,
                )
                for key, created_at in rows
            ]
        )
        await session.commit()


async def _remaining_keys(
    sessions: async_sessionmaker[AsyncSession], trigger_id: uuid.UUID
) -> set[str]:
    async with sessions() as session:
        result = await session.scalars(
            sa.select(TriggerEmissionReceipt.emission_key).where(
                TriggerEmissionReceipt.trigger_id == trigger_id
            )
        )
        return set(result.all())


async def test_prune_deletes_only_rows_past_retention_in_batches(
    receipt_db: tuple[
        async_sessionmaker[AsyncSession], uuid.UUID, uuid.UUID, uuid.UUID
    ],
) -> None:
    sessions, _org_id, workspace_id, trigger_id = receipt_db
    now = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
    cutoff = now - receipt_retention_period()

    # 12 expired rows including tied timestamps so cursor advancement with >=
    # is exercised without skipping tied rows.
    tied_ts = cutoff - timedelta(days=2)
    expired_rows = (
        [
            (f"expired-oldest-{i}", cutoff - timedelta(days=5, minutes=i))
            for i in range(4)
        ]
        + [(f"expired-tied-{i}", tied_ts) for i in range(6)]
        + [
            ("expired-just-before-1", cutoff - timedelta(seconds=1)),
            ("expired-just-before-2", cutoff - timedelta(microseconds=1)),
        ]
    )
    kept_rows = [
        ("kept-exact-cutoff", cutoff),
        ("kept-horizon", now - receipt_admission_horizon()),
        ("kept-1h", now - timedelta(hours=1)),
        ("kept-now", now),
    ]
    await _insert_receipts(
        sessions,
        workspace_id=workspace_id,
        trigger_id=trigger_id,
        rows=expired_rows + kept_rows,
    )

    progress: list[ReceiptRetentionReport] = []
    sessions_opened = 0

    @asynccontextmanager
    async def counting_factory() -> AsyncIterator[AsyncSession]:
        nonlocal sessions_opened
        sessions_opened += 1
        async with sessions() as session:
            yield session

    report = await prune_expired_trigger_emission_receipts(
        retention=receipt_retention_period(),
        batch_size=5,
        max_rows=100,
        now=now,
        on_progress=progress.append,
        session_factory=counting_factory,
    )

    assert report == ReceiptRetentionReport(deleted=12, batches=3, hit_cap=False)
    assert sessions_opened == 3
    assert [p.deleted for p in progress] == [5, 10, 12]
    assert await _remaining_keys(sessions, trigger_id) == {k for k, _ in kept_rows}


async def test_prune_respects_per_run_cap_and_resumes_on_next_run(
    receipt_db: tuple[
        async_sessionmaker[AsyncSession], uuid.UUID, uuid.UUID, uuid.UUID
    ],
) -> None:
    sessions, _org_id, workspace_id, trigger_id = receipt_db
    now = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
    expired_at = now - receipt_retention_period() - timedelta(days=3)

    await _insert_receipts(
        sessions,
        workspace_id=workspace_id,
        trigger_id=trigger_id,
        rows=[(f"expired-{i}", expired_at + timedelta(seconds=i)) for i in range(12)]
        + [("fresh", now - timedelta(hours=1))],
    )

    first = await prune_expired_trigger_emission_receipts(
        retention=receipt_retention_period(),
        batch_size=5,
        max_rows=7,
        now=now,
        session_factory=_session_factory(sessions),
    )
    assert first == ReceiptRetentionReport(deleted=7, batches=2, hit_cap=True)
    assert len(await _remaining_keys(sessions, trigger_id)) == 6

    second = await prune_expired_trigger_emission_receipts(
        retention=receipt_retention_period(),
        batch_size=5,
        max_rows=7,
        now=now,
        session_factory=_session_factory(sessions),
    )
    assert second == ReceiptRetentionReport(deleted=5, batches=1, hit_cap=False)
    assert await _remaining_keys(sessions, trigger_id) == {"fresh"}


async def test_default_retention_is_24h_horizon_plus_6h_buffer() -> None:
    assert receipt_admission_horizon() == timedelta(hours=24)
    assert receipt_retention_period() == timedelta(hours=30)


async def test_prune_rejects_retention_inside_admission_horizon_plus_buffer() -> None:
    table = TriggerEmissionReceipt.__table__
    assert isinstance(table, sa.Table)
    assert any(
        idx.name == "ix_trigger_emission_receipt_created_at" for idx in table.indexes
    )
    with pytest.raises(ValueError, match="must be at least"):
        await prune_expired_trigger_emission_receipts(
            retention=receipt_admission_horizon()
            + MIN_RETENTION_BUFFER
            - timedelta(seconds=1)
        )


async def test_prune_activity_heartbeats_per_batch_and_respects_retry_budget(
    retention_enabled: None,
    monkeypatch: pytest.MonkeyPatch,
    receipt_db: tuple[
        async_sessionmaker[AsyncSession], uuid.UUID, uuid.UUID, uuid.UUID
    ],
) -> None:
    sessions, _org_id, workspace_id, trigger_id = receipt_db
    expired_at = datetime.now(UTC) - receipt_retention_period() - timedelta(days=2)
    await _insert_receipts(
        sessions,
        workspace_id=workspace_id,
        trigger_id=trigger_id,
        rows=[(f"act-expired-{i}", expired_at + timedelta(seconds=i)) for i in range(9)]
        + [("act-fresh", datetime.now(UTC))],
    )

    monkeypatch.setattr(
        retention,
        "get_async_session_bypass_rls_context_manager",
        _session_factory(sessions),
    )
    monkeypatch.setattr(retention, "DEFAULT_BATCH_SIZE", 3)
    monkeypatch.setattr(retention, "DEFAULT_MAX_ROWS_PER_RUN", 10)

    # Simulate a retry that already deleted 4 rows on an earlier attempt:
    # remaining budget is 6 rows (2 batches of 3).
    heartbeats: list[tuple[object, ...]] = []
    env = ActivityEnvironment()
    env.info = dataclasses.replace(env.info, attempt=2, heartbeat_details=[4])
    env.on_heartbeat = lambda *details: heartbeats.append(details)

    report = await env.run(prune_trigger_emission_receipts_activity)

    assert report == ReceiptRetentionReport(deleted=10, batches=2, hit_cap=True)
    assert heartbeats == [(4,), (7,), (10,)]
    # 9 expired - 6 deleted + 1 fresh = 4 rows remaining.
    remaining = await _remaining_keys(sessions, trigger_id)
    assert "act-fresh" in remaining
    assert len(remaining) == 4


async def test_prune_activity_is_a_no_op_while_retention_is_disabled(
    monkeypatch: pytest.MonkeyPatch,
    receipt_db: tuple[
        async_sessionmaker[AsyncSession], uuid.UUID, uuid.UUID, uuid.UUID
    ],
) -> None:
    sessions, _org_id, workspace_id, trigger_id = receipt_db
    expired_at = datetime.now(UTC) - receipt_retention_period() - timedelta(days=2)
    await _insert_receipts(
        sessions,
        workspace_id=workspace_id,
        trigger_id=trigger_id,
        rows=[("off-expired", expired_at)],
    )
    monkeypatch.setattr(
        retention,
        "get_async_session_bypass_rls_context_manager",
        _session_factory(sessions),
    )
    assert (
        retention.config.TRACECAT__TRIGGER_EMISSION_RECEIPT_RETENTION_ENABLED is False
    )

    report = await ActivityEnvironment().run(prune_trigger_emission_receipts_activity)

    assert report == ReceiptRetentionReport()
    assert await _remaining_keys(sessions, trigger_id) == {"off-expired"}


async def test_schedule_lifespan_registers_nothing_while_retention_is_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ensure = AsyncMock()
    monkeypatch.setattr(retention, "ensure_trigger_receipt_retention_schedule", ensure)
    async with retention.trigger_receipt_retention_schedule_lifespan(
        Mock(spec=Client), "synthetic-queue"
    ):
        await asyncio.sleep(0)
    ensure.assert_not_awaited()


@pytest.mark.temporal
async def test_schedule_skips_overlapping_trigger_while_run_is_active() -> None:
    first_started = asyncio.Event()
    second_started = asyncio.Event()
    release_first = asyncio.Event()
    invocations = 0

    @activity.defn(name="prune_trigger_emission_receipts_activity")
    async def controlled_prune() -> ReceiptRetentionReport:
        nonlocal invocations
        invocations += 1
        if invocations == 1:
            first_started.set()
            await release_first.wait()
        else:
            second_started.set()
        return ReceiptRetentionReport(deleted=5, batches=1, hit_cap=False)

    async with await WorkflowEnvironment.start_local(
        data_converter=pydantic_data_converter
    ) as env:
        queue = f"synthetic-receipt-retention-{uuid.uuid4().hex}"
        await ensure_trigger_receipt_retention_schedule(env.client, queue)
        handle = env.client.get_schedule_handle(RETENTION_SCHEDULE_ID)
        try:
            async with Worker(
                env.client,
                task_queue=queue,
                workflows=[TriggerEmissionReceiptRetentionWorkflow],
                activities=[controlled_prune],
                workflow_runner=new_sandbox_runner(),
            ):
                await handle.trigger()
                await asyncio.wait_for(first_started.wait(), 10)

                # Triggering again while the first run is active is skipped by
                # ScheduleOverlapPolicy.SKIP.
                await handle.trigger()
                desc = await handle.describe()
                assert len(desc.info.running_actions) == 1
                assert invocations == 1

                release_first.set()
                async with asyncio.timeout(10):
                    while (await handle.describe()).info.running_actions:
                        await asyncio.sleep(0.05)
                assert invocations == 1

                # Once the first run finishes, the next trigger starts cleanly.
                await handle.trigger()
                await asyncio.wait_for(second_started.wait(), 10)
                assert invocations == 2
        finally:
            await handle.delete()


@pytest.mark.temporal
async def test_schedule_registers_hourly_skip_and_preserves_operator_pause() -> None:
    async with await WorkflowEnvironment.start_local(
        data_converter=pydantic_data_converter
    ) as env:
        queue = f"synthetic-receipt-schedule-{uuid.uuid4().hex}"
        await ensure_trigger_receipt_retention_schedule(env.client, queue)
        handle = env.client.get_schedule_handle(RETENTION_SCHEDULE_ID)
        try:
            desc = await handle.describe()
            action = desc.schedule.action
            assert isinstance(action, ScheduleActionStartWorkflow)
            assert action.id == RETENTION_WORKFLOW_ID
            assert action.task_queue == queue
            assert [i.every for i in desc.schedule.spec.intervals] == [
                RETENTION_SCHEDULE_INTERVAL
            ]
            assert desc.schedule.policy.overlap == ScheduleOverlapPolicy.SKIP

            # Reconciling again preserves an operator pause.
            await handle.pause()
            await ensure_trigger_receipt_retention_schedule(env.client, queue)
            assert (await handle.describe()).schedule.state.paused is True
        finally:
            await handle.delete()


@pytest.mark.parametrize("failure", ["create", "update", "timeout"])
async def test_schedule_reconcile_retries_without_exiting_worker(
    retention_enabled: None, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    client = Mock(spec=Client)
    recovered = asyncio.Event()
    calls = 0

    async def create(*_args: object) -> None:
        nonlocal calls
        calls += 1
        if failure == "update":
            raise ScheduleAlreadyRunningError()
        if calls == 1:
            if failure == "timeout":
                await asyncio.Event().wait()
            raise RuntimeError("synthetic private RPC details")
        recovered.set()

    async def update(*_args: object) -> None:
        if calls == 1:
            raise RuntimeError("synthetic private update details")
        recovered.set()

    client.create_schedule = AsyncMock(side_effect=create)
    client.get_schedule_handle.return_value.update = AsyncMock(side_effect=update)
    client.get_schedule_handle.return_value.describe = AsyncMock(
        return_value=Mock(info=Mock(running_actions=[]))
    )
    monkeypatch.setattr(retention, "_RECONCILE_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(retention, "_RETRY_DELAY_SECONDS", 0)
    warning = Mock()
    monkeypatch.setattr(retention.logger, "warning", warning)

    async with retention.trigger_receipt_retention_schedule_lifespan(
        client, "synthetic-queue"
    ):
        await asyncio.wait_for(recovered.wait(), 1)

    assert calls == 2
    warning.assert_called_once_with(
        "Trigger receipt retention schedule reconciliation failed; "
        "retrying in 30 seconds",
        error_type="TimeoutError" if failure == "timeout" else "RuntimeError",
    )


async def test_schedule_lifespan_cancels_cleanly_on_shutdown(
    retention_enabled: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def hung(*_args: object) -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(retention, "ensure_trigger_receipt_retention_schedule", hung)
    async with asyncio.timeout(1):
        async with retention.trigger_receipt_retention_schedule_lifespan(
            Mock(spec=Client), "synthetic-queue"
        ):
            await entered.wait()
        assert cancelled.is_set()
