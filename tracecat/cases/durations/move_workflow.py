"""Backfill change lines, then move duration definitions onto them, once.

The background worker starts ``CaseDurationMoveWorkflow`` on startup until
the move is recorded as done (see ``tracecat.cases.durations.move``). The
backfill runs first: definitions only move once old cases have the change
lines their new anchors read.
"""

from __future__ import annotations

from datetime import timedelta

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from tracecat.cases.change_line_backfill.activities import (
        case_event_change_backfill_activity,
    )
    from tracecat.cases.change_line_backfill.types import (
        CaseEventChangeBackfillReport,
    )
    from tracecat.cases.durations.types import CaseDurationMoveReport


ROLLBACK_WINDOW = timedelta(days=1)
"""How long after the first backfill the move waits. Until it runs, nothing is
converted, so rolling the app back needs nothing undone; and by then older app
versions that write events without change lines have rolled out."""


@workflow.defn
class CaseDurationMoveWorkflow:
    """Backfill change lines for old events, wait, then move definitions."""

    @workflow.run
    async def run(self) -> CaseDurationMoveReport:
        first = await self._backfill(start_after=0)
        await workflow.sleep(ROLLBACK_WINDOW)
        # Lines for events older app versions wrote during the rollout.
        await self._backfill(start_after=first.last_surrogate_id)
        return await workflow.execute_activity(
            move_case_duration_definitions_activity,
            start_to_close_timeout=timedelta(minutes=30),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

    async def _backfill(self, *, start_after: int) -> CaseEventChangeBackfillReport:
        report = await workflow.execute_activity(
            case_event_change_backfill_activity,
            start_after,
            start_to_close_timeout=timedelta(days=1),
            heartbeat_timeout=timedelta(minutes=5),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        if report.parse_failures:
            workflow.logger.warning(
                "Change line backfill skipped %d events it could not parse; "
                "value-change anchors won't match them",
                report.parse_failures,
            )
        workflow.logger.info("Backfilled change lines: %s", report)
        return report


@activity.defn
async def move_case_duration_definitions_activity() -> CaseDurationMoveReport:
    """Move every workspace's definitions and record that the move is done."""
    from tracecat.cases.durations.move import move_definitions
    from tracecat.db.engine import get_async_session_bypass_rls_context_manager

    async with get_async_session_bypass_rls_context_manager() as session:
        return await move_definitions(session)
