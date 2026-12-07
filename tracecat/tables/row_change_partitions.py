"""Keep ``table_row_change`` partitioned ahead of time and within retention.

A daily Temporal schedule on the background worker's queue runs one activity.
It calls ``maintain_table_row_change_partitions`` (a database function the
migration installs), which creates the monthly partitions for this month and
the next three, and drops months that ended more than
``TRACECAT__TABLE_ROW_CHANGE_RETENTION_DAYS`` ago. The function takes an
advisory lock and skips partitions that exist, so two workers, or a retried
run, can call it at the same time.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import timedelta

from temporalio import activity, workflow
from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleAlreadyRunningError,
    ScheduleIntervalSpec,
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleSpec,
    ScheduleUpdate,
    ScheduleUpdateInput,
)
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    import sqlalchemy as sa
    from sqlalchemy.ext.asyncio import AsyncSession

    from tracecat import config
    from tracecat.db.engine import get_async_session_bypass_rls_context_manager
    from tracecat.logger import logger

SCHEDULE_ID = "table-row-change-partitions-v1"
MONTHS_AHEAD = 3
"""Months after the current one that always have a partition."""
_RETRY_DELAY_SECONDS = 30


async def maintain_partitions(session: AsyncSession, *, retention_days: int) -> None:
    """Create the coming months' partitions and drop the expired ones.

    Args:
        session: Any session; the function runs as its owner.
        retention_days: Drop months that ended more than this many days ago.
    """
    await session.execute(
        sa.text("SELECT public.maintain_table_row_change_partitions(:months, :days)"),
        {"months": MONTHS_AHEAD, "days": retention_days},
    )


@activity.defn
async def maintain_table_row_change_partitions() -> None:
    """Run the partition maintenance in its own transaction."""
    async with get_async_session_bypass_rls_context_manager() as session:
        await maintain_partitions(
            session, retention_days=config.TRACECAT__TABLE_ROW_CHANGE_RETENTION_DAYS
        )
        await session.commit()


@workflow.defn
class TableRowChangePartitionsWorkflow:
    """One maintenance run; the schedule starts one a day."""

    @workflow.run
    async def run(self) -> None:
        await workflow.execute_activity(
            maintain_table_row_change_partitions,
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=RetryPolicy(
                initial_interval=timedelta(minutes=1), maximum_attempts=5
            ),
        )


async def ensure_partitions_schedule(client: Client, task_queue: str) -> None:
    """Create the daily schedule, or point it at this queue; keep a pause."""
    schedule = Schedule(
        action=ScheduleActionStartWorkflow(
            TableRowChangePartitionsWorkflow.run,
            id="table-row-change-partitions",
            task_queue=task_queue,
        ),
        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(days=1))]),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
    )
    try:
        # Run once now too: a worker that was down for a while catches up.
        await client.create_schedule(SCHEDULE_ID, schedule, trigger_immediately=True)
    except ScheduleAlreadyRunningError:

        def update(current: ScheduleUpdateInput) -> ScheduleUpdate:
            schedule.state = current.description.schedule.state
            return ScheduleUpdate(schedule=schedule)

        await client.get_schedule_handle(SCHEDULE_ID).update(update)


async def _keep_partitions_schedule(client: Client, task_queue: str) -> None:
    """Ensure the schedule once, retrying until it succeeds.

    Never log raw RPC error contents.
    """
    while True:
        try:
            await ensure_partitions_schedule(client, task_queue)
            return
        except Exception as exc:
            logger.warning(
                "Table row history partition schedule setup failed; retrying",
                error_type=type(exc).__name__,
            )
        await asyncio.sleep(_RETRY_DELAY_SECONDS)


@asynccontextmanager
async def row_change_partitions_lifespan(
    client: Client, task_queue: str
) -> AsyncIterator[None]:
    """Set up the schedule in the background without delaying worker startup."""
    task = asyncio.create_task(_keep_partitions_schedule(client, task_queue))
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
