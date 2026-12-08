"""Backfill change lines, then move duration definitions onto them, once.

The background worker starts ``CaseDurationMoveWorkflow``, and checks every
hour that it is running, until the move is recorded as done (see
``tracecat.cases.durations.move``). The backfill runs first: definitions only
move once old cases have the change lines their new anchors read.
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
"""How long after the first backfill the move waits. Until it runs, no stored
definition is converted, so rolling the app back is safe unless someone built
a duration on a field change; and by then older app versions that write events
without change lines have rolled out."""

_RESCAN_MARGIN = 10_000
"""How far before the first backfill's last event the second one starts. An
event whose ID was taken before the first scan passed it but that committed
after would otherwise be skipped; rescanning lines that exist is a no-op."""

# Retry until it works, so a transient failure doesn't end the run. During a
# rolling deploy, an old worker can poll an activity it doesn't have yet. The
# worker's hourly check (move.py) restarts a run that ends anyway, such as one
# past its execution timeout.
_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=10),
    maximum_interval=timedelta(minutes=10),
    maximum_attempts=0,
)


@workflow.defn
class CaseDurationMoveWorkflow:
    """Backfill change lines for old events, wait, then move definitions."""

    @workflow.run
    async def run(self) -> CaseDurationMoveReport:
        # A worker can start a run just after another one finished.
        if await workflow.execute_activity(
            case_duration_move_done_activity,
            start_to_close_timeout=timedelta(minutes=1),
            retry_policy=_RETRY_POLICY,
        ):
            return CaseDurationMoveReport(
                definitions_seen=0, definitions_moved=0, definitions_failed=0
            )
        first = await self._backfill(start_after=0)
        await workflow.sleep(ROLLBACK_WINDOW)
        # Lines for events older app versions wrote during the rollout.
        await self._backfill(
            start_after=max(first.last_surrogate_id - _RESCAN_MARGIN, 0)
        )
        return await workflow.execute_activity(
            move_case_duration_definitions_activity,
            start_to_close_timeout=timedelta(minutes=30),
            retry_policy=_RETRY_POLICY,
        )

    async def _backfill(self, *, start_after: int) -> CaseEventChangeBackfillReport:
        report = await workflow.execute_activity(
            case_event_change_backfill_activity,
            start_after,
            start_to_close_timeout=timedelta(days=1),
            heartbeat_timeout=timedelta(minutes=5),
            retry_policy=_RETRY_POLICY,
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


@activity.defn
async def case_duration_move_done_activity() -> bool:
    """Whether the move is already recorded as done."""
    from tracecat.cases.durations.conversion import move_is_done
    from tracecat.db.engine import get_async_session_bypass_rls_context_manager

    async with get_async_session_bypass_rls_context_manager() as session:
        return await move_is_done(session)
