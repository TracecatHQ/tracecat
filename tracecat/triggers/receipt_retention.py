"""Singleton Temporal workflow and hourly schedule that prune trigger receipts.

``trigger_emission_receipt`` stores one row per delivered event-queue emission
for deduplication. The relay rejects emissions older than ``DEDUPE_HORIZON_DAYS``
(7 days), so rows older than ``TRACECAT__TRIGGER_EMISSION_RECEIPT_RETENTION_DAYS``
(default and minimum 8 days, leaving a 1-day buffer for clock skew) are deleted
in bounded batches.

Hosted on the background worker following the ``SearchIndexDispatcher`` schedule
pattern (``tracecat.search.indexing_schedule``):

- An hourly Temporal schedule (``RETENTION_SCHEDULE_ID``) starts
  ``TriggerEmissionReceiptRetentionWorkflow`` with
  ``ScheduleOverlapPolicy.SKIP`` so overlapping runs are skipped.
- Direct starts use ``start_trigger_receipt_retention`` with fixed workflow ID
  ``RETENTION_WORKFLOW_ID``, ``WorkflowIDReusePolicy.ALLOW_DUPLICATE``, and
  ``WorkflowIDConflictPolicy.USE_EXISTING`` so only one run executes at a time.
- Each batch deletes up to ``DEFAULT_BATCH_SIZE`` (5,000) rows by ``ctid`` in
  its own short bypass-RLS transaction with a 2-second ``lock_timeout``,
  advancing a ``created_at`` lower bound so subsequent batches seek past just-
  deleted index entries instead of rescanning dead tuples.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from temporalio import activity, workflow
from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionExecutionStartWorkflow,
    ScheduleActionStartWorkflow,
    ScheduleAlreadyRunningError,
    ScheduleIntervalSpec,
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleSpec,
    ScheduleUpdate,
    ScheduleUpdateInput,
    WorkflowExecutionStatus,
    WorkflowHandle,
)
from temporalio.common import (
    RetryPolicy,
    WorkflowIDConflictPolicy,
    WorkflowIDReusePolicy,
)

with workflow.unsafe.imports_passed_through():
    import sqlalchemy as sa
    from sqlalchemy.ext.asyncio import AsyncSession

    from tracecat import config
    from tracecat.db.engine import get_async_session_bypass_rls_context_manager
    from tracecat.logger import logger

DEDUPE_HORIZON_DAYS = 7
"""Maximum emission age the event-queue relay will still admit or redrive."""

MIN_RETENTION_DAYS = DEDUPE_HORIZON_DAYS + 1
"""Minimum receipt retention (8 days): 7-day relay horizon plus 1-day skew buffer."""

DEFAULT_BATCH_SIZE = 5_000
"""Rows deleted per committed transaction."""

DEFAULT_MAX_ROWS_PER_RUN = 1_000_000
"""Maximum rows deleted in one hourly workflow run (200 batches of 5,000)."""

RETENTION_SCHEDULE_INTERVAL = timedelta(hours=1)
RETENTION_SCHEDULE_ID = "trigger-emission-receipt-retention-v1"
RETENTION_WORKFLOW_ID = "trigger-emission-receipt-retention"

_LOCK_TIMEOUT = "2s"
_ACTIVITY_START_TO_CLOSE_TIMEOUT = timedelta(minutes=30)
_ACTIVITY_HEARTBEAT_TIMEOUT = timedelta(minutes=2)
_WORKFLOW_EXECUTION_TIMEOUT = timedelta(minutes=50)
_ACTIVITY_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=10),
    maximum_interval=timedelta(minutes=2),
    maximum_attempts=3,
)
_RECONCILE_TIMEOUT_SECONDS = 30
_RETRY_DELAY_SECONDS = 30
_RECONCILE_INTERVAL_SECONDS = 600

_SET_LOCK_TIMEOUT_SQL = sa.text(
    "SELECT set_config('lock_timeout', :lock_timeout, true)"
)
_DELETE_BATCH_FIRST_SQL = sa.text("""
    WITH deleted AS (
        DELETE FROM public.trigger_emission_receipt
        WHERE ctid IN (
            SELECT ctid
            FROM public.trigger_emission_receipt
            WHERE created_at < :cutoff
            ORDER BY created_at
            LIMIT :batch_size
        )
        RETURNING created_at
    )
    SELECT count(*), max(created_at) FROM deleted
""")
_DELETE_BATCH_AFTER_SQL = sa.text("""
    WITH deleted AS (
        DELETE FROM public.trigger_emission_receipt
        WHERE ctid IN (
            SELECT ctid
            FROM public.trigger_emission_receipt
            WHERE created_at >= :after AND created_at < :cutoff
            ORDER BY created_at
            LIMIT :batch_size
        )
        RETURNING created_at
    )
    SELECT count(*), max(created_at) FROM deleted
""")


@dataclass(frozen=True, slots=True)
class ReceiptRetentionReport:
    """Totals for one trigger emission receipt retention run."""

    deleted: int = 0
    batches: int = 0
    hit_cap: bool = False


async def delete_expired_receipt_batch(
    session: AsyncSession,
    *,
    cutoff: datetime,
    batch_size: int = DEFAULT_BATCH_SIZE,
    after: datetime | None = None,
    lock_timeout: str = _LOCK_TIMEOUT,
) -> tuple[int, datetime | None]:
    """Delete up to ``batch_size`` receipts with ``created_at < cutoff``.

    Uses a transaction-local ``lock_timeout`` so maintenance never queues behind
    long locks. Returns ``(deleted_count, max_deleted_created_at)``.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")

    await session.execute(_SET_LOCK_TIMEOUT_SQL, {"lock_timeout": lock_timeout})
    if after is None:
        row = (
            (
                await session.execute(
                    _DELETE_BATCH_FIRST_SQL,
                    {"cutoff": cutoff, "batch_size": batch_size},
                )
            )
            .tuples()
            .one()
        )
    else:
        row = (
            (
                await session.execute(
                    _DELETE_BATCH_AFTER_SQL,
                    {"after": after, "cutoff": cutoff, "batch_size": batch_size},
                )
            )
            .tuples()
            .one()
        )
    deleted, max_created_at = row
    return int(deleted), max_created_at


async def prune_expired_trigger_emission_receipts(
    *,
    retention_days: int | None = None,
    batch_size: int | None = None,
    max_rows: int | None = None,
    now: datetime | None = None,
    on_progress: Callable[[ReceiptRetentionReport], None] | None = None,
    session_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]]
    | None = None,
) -> ReceiptRetentionReport:
    """Delete expired trigger emission receipts in committed bypass-RLS batches.

    Each batch opens a fresh bypass-RLS session because ``set_config(..., true)``
    is transaction-local, so committing after a batch clears the previous
    transaction's RLS bypass flag.
    """
    effective_retention = (
        config.TRACECAT__TRIGGER_EMISSION_RECEIPT_RETENTION_DAYS
        if retention_days is None
        else retention_days
    )
    effective_batch_size = DEFAULT_BATCH_SIZE if batch_size is None else batch_size
    effective_max_rows = DEFAULT_MAX_ROWS_PER_RUN if max_rows is None else max_rows
    effective_session_factory = (
        get_async_session_bypass_rls_context_manager
        if session_factory is None
        else session_factory
    )
    if effective_retention < MIN_RETENTION_DAYS:
        raise ValueError(
            f"retention_days ({effective_retention}) must be at least "
            f"{MIN_RETENTION_DAYS} (relay redrive horizon is {DEDUPE_HORIZON_DAYS} days)"
        )
    if effective_batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    if effective_max_rows < 1:
        raise ValueError("max_rows must be at least 1")

    cutoff = (now or datetime.now(UTC)) - timedelta(days=effective_retention)
    deleted_total = 0
    batches = 0
    hit_cap = False
    after: datetime | None = None

    while deleted_total < effective_max_rows:
        limit = min(effective_batch_size, effective_max_rows - deleted_total)
        async with effective_session_factory() as session:
            deleted, max_created_at = await delete_expired_receipt_batch(
                session,
                cutoff=cutoff,
                batch_size=limit,
                after=after,
            )
            await session.commit()

        if deleted == 0:
            break

        deleted_total += deleted
        batches += 1
        after = max_created_at
        hit_cap = deleted_total >= effective_max_rows
        report = ReceiptRetentionReport(
            deleted=deleted_total,
            batches=batches,
            hit_cap=hit_cap,
        )
        if on_progress is not None:
            on_progress(report)
        if deleted < limit or hit_cap:
            break

    return ReceiptRetentionReport(
        deleted=deleted_total,
        batches=batches,
        hit_cap=hit_cap,
    )


def _prior_deleted_from_heartbeat() -> int:
    """Recover the deleted-row count from an earlier retry attempt's heartbeat."""
    details = activity.info().heartbeat_details
    if not details:
        return 0
    raw = details[0]
    if isinstance(raw, int):
        return max(0, raw)
    return 0


@activity.defn
async def prune_trigger_emission_receipts_activity() -> ReceiptRetentionReport:
    """Prune expired ``trigger_emission_receipt`` rows with per-batch heartbeats."""
    prior_deleted = _prior_deleted_from_heartbeat()
    remaining_budget = DEFAULT_MAX_ROWS_PER_RUN - prior_deleted
    if remaining_budget <= 0:
        return ReceiptRetentionReport(deleted=prior_deleted, batches=0, hit_cap=True)

    activity.heartbeat(prior_deleted)
    report = await prune_expired_trigger_emission_receipts(
        max_rows=remaining_budget,
        on_progress=lambda progress: activity.heartbeat(
            prior_deleted + progress.deleted
        ),
    )
    total_deleted = prior_deleted + report.deleted
    if total_deleted > 0 or report.hit_cap:
        logger.info(
            "Pruned expired trigger emission receipts",
            deleted=total_deleted,
            batches=report.batches,
            hit_cap=report.hit_cap,
            retention_days=config.TRACECAT__TRIGGER_EMISSION_RECEIPT_RETENTION_DAYS,
        )
    return ReceiptRetentionReport(
        deleted=total_deleted,
        batches=report.batches,
        hit_cap=report.hit_cap,
    )


@workflow.defn
class TriggerEmissionReceiptRetentionWorkflow:
    """Singleton maintenance workflow that prunes expired trigger receipts."""

    @workflow.run
    async def run(self) -> ReceiptRetentionReport:
        return await workflow.execute_activity(
            prune_trigger_emission_receipts_activity,
            start_to_close_timeout=_ACTIVITY_START_TO_CLOSE_TIMEOUT,
            heartbeat_timeout=_ACTIVITY_HEARTBEAT_TIMEOUT,
            retry_policy=_ACTIVITY_RETRY_POLICY,
        )


async def start_trigger_receipt_retention(
    client: Client,
    task_queue: str,
) -> WorkflowHandle[TriggerEmissionReceiptRetentionWorkflow, ReceiptRetentionReport]:
    """Start the singleton retention workflow, or attach to an already-running one."""
    return await client.start_workflow(
        TriggerEmissionReceiptRetentionWorkflow.run,
        id=RETENTION_WORKFLOW_ID,
        task_queue=task_queue,
        execution_timeout=_WORKFLOW_EXECUTION_TIMEOUT,
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )


def _build_schedule(task_queue: str) -> Schedule:
    return Schedule(
        action=ScheduleActionStartWorkflow(
            TriggerEmissionReceiptRetentionWorkflow.run,
            id=RETENTION_WORKFLOW_ID,
            task_queue=task_queue,
            execution_timeout=_WORKFLOW_EXECUTION_TIMEOUT,
        ),
        spec=ScheduleSpec(
            intervals=[ScheduleIntervalSpec(every=RETENTION_SCHEDULE_INTERVAL)]
        ),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
    )


async def ensure_trigger_receipt_retention_schedule(
    client: Client, task_queue: str
) -> None:
    """Idempotent across replicas; preserve an operator's schedule pause."""
    schedule = _build_schedule(task_queue)
    try:
        await client.create_schedule(RETENTION_SCHEDULE_ID, schedule)
    except ScheduleAlreadyRunningError:

        def update(current: ScheduleUpdateInput) -> ScheduleUpdate:
            schedule.state = current.description.schedule.state
            return ScheduleUpdate(schedule=schedule)

        handle = client.get_schedule_handle(RETENTION_SCHEDULE_ID)
        await handle.update(update)
        await _terminate_runs_on_other_queues(client, task_queue)


async def _terminate_runs_on_other_queues(client: Client, task_queue: str) -> None:
    """Terminate a scheduled run stranded on a queue that no longer hosts it.

    With ``ScheduleOverlapPolicy.SKIP``, a stranded run would block all future
    hourly runs. Retention is idempotent, so the next run picks up cleanly.
    """
    description = await client.get_schedule_handle(RETENTION_SCHEDULE_ID).describe()
    for action in description.info.running_actions:
        if not isinstance(action, ScheduleActionExecutionStartWorkflow):
            continue
        run = client.get_workflow_handle(action.workflow_id)
        execution = await run.describe()
        if (
            execution.status == WorkflowExecutionStatus.RUNNING
            and execution.task_queue != task_queue
        ):
            await run.terminate(
                reason="Trigger receipt retention moved to another task queue"
            )
            logger.info(
                "Terminated trigger receipt retention run on a previous task queue"
            )


async def _reconcile_retention_schedule(client: Client, task_queue: str) -> None:
    """Reconcile periodically without logging raw RPC error contents."""
    while True:
        delay = _RECONCILE_INTERVAL_SECONDS
        try:
            async with asyncio.timeout(_RECONCILE_TIMEOUT_SECONDS):
                await ensure_trigger_receipt_retention_schedule(client, task_queue)
        except Exception as exc:
            delay = _RETRY_DELAY_SECONDS
            logger.warning(
                "Trigger receipt retention schedule reconciliation failed; "
                "retrying in 30 seconds",
                error_type=type(exc).__name__,
            )
        await asyncio.sleep(delay)


@asynccontextmanager
async def trigger_receipt_retention_schedule_lifespan(
    client: Client, task_queue: str
) -> AsyncIterator[None]:
    """Reconcile the retention schedule without delaying worker startup or shutdown."""
    task = asyncio.create_task(_reconcile_retention_schedule(client, task_queue))
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
