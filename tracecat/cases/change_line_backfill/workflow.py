"""Durable workflow for the case event change line backfill."""

from __future__ import annotations

import asyncio
from datetime import timedelta

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from tracecat.cases.change_line_backfill.types import (
        CaseEventChangeBackfillReport,
    )


_KEEP_ALIVE_SECONDS = 60
"""How often the activity heartbeats while a batch is still running."""


@workflow.defn
class CaseEventChangeBackfillWorkflow:
    """Run the resumable backfill outside the HTTP request lifecycle."""

    @workflow.run
    async def run(self) -> CaseEventChangeBackfillReport:
        return await workflow.execute_activity(
            case_event_change_backfill_activity,
            start_to_close_timeout=timedelta(days=1),
            heartbeat_timeout=timedelta(minutes=5),
            # Each batch commits on its own and is heartbeated with the totals
            # so far, so a retry (say, after a worker restart) resumes after
            # the last batch it heard of and the report still covers the run.
            retry_policy=RetryPolicy(maximum_attempts=3),
        )


@activity.defn
async def case_event_change_backfill_activity() -> CaseEventChangeBackfillReport:
    """Run the backfill with an unrestricted system database session."""
    from tracecat.cases.change_line_backfill.backfill import (
        CaseEventChangeBackfill,
        report_from_heartbeat,
    )
    from tracecat.db.engine import get_async_session_bypass_rls_context_manager

    resume_from = report_from_heartbeat(activity.info().heartbeat_details)
    latest = resume_from or CaseEventChangeBackfillReport()

    def heartbeat(report: CaseEventChangeBackfillReport) -> None:
        nonlocal latest
        latest = report
        activity.heartbeat(report)

    async def keep_alive() -> None:
        # One batch query can outlast the heartbeat timeout, such as the last
        # one, which reads every newer event before it finds none left.
        while True:
            await asyncio.sleep(_KEEP_ALIVE_SECONDS)
            activity.heartbeat(latest)

    keep_alive_task = asyncio.create_task(keep_alive())
    try:
        async with get_async_session_bypass_rls_context_manager() as session:
            return await CaseEventChangeBackfill(session).run(
                resume_from=resume_from, on_progress=heartbeat
            )
    finally:
        keep_alive_task.cancel()
