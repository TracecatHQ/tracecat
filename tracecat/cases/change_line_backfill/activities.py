"""The change line backfill as a Temporal activity.

``tracecat.cases.durations.move_workflow`` runs it once per deployment, before
and after moving duration definitions onto change lines.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress

from temporalio import activity, workflow

with workflow.unsafe.imports_passed_through():
    from tracecat.cases.change_line_backfill.types import (
        CaseEventChangeBackfillReport,
    )


_KEEP_ALIVE_SECONDS = 60
"""How often the activity heartbeats while a batch is still running."""


@activity.defn
async def case_event_change_backfill_activity(
    start_after: int,
) -> CaseEventChangeBackfillReport:
    """Run the backfill with an unrestricted system database session.

    Args:
        start_after: Start after this ``case_event.surrogate_id``, such as
            where an earlier run ended.
    """
    from tracecat.cases.change_line_backfill.backfill import (
        CaseEventChangeBackfill,
        report_from_heartbeat,
    )
    from tracecat.db.engine import get_async_session_bypass_rls_context_manager

    resume_from = report_from_heartbeat(
        activity.info().heartbeat_details
    ) or CaseEventChangeBackfillReport(last_surrogate_id=start_after)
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
        with suppress(asyncio.CancelledError):
            await keep_alive_task
