"""Backfill change lines, then move duration definitions onto them, once.

The background worker starts ``CaseDurationMoveWorkflow``, and checks every
hour that it is running, until the move is recorded as done (see
``tracecat.cases.durations.move``). The backfill runs first: definitions only
move once old cases have the change lines their new anchors read.
"""

from __future__ import annotations

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from tracecat.cases.change_line_backfill.activities import (
        case_event_change_backfill_activity,
    )
    from tracecat.cases.change_line_backfill.types import (
        CaseEventChangeBackfillReport,
    )
    from tracecat.cases.durations.move_activities import (
        case_duration_move_done_activity,
        move_case_duration_definitions_activity,
    )
    from tracecat.cases.durations.types import CaseDurationMoveReport
    from tracecat.cases.enums import CaseEventType


ROLLBACK_WINDOW = timedelta(days=1)
"""How long after the first backfill the move waits, so older app versions
that write events without change lines have rolled out by then."""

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
        unparsed = await self._backfill()
        await workflow.sleep(ROLLBACK_WINDOW)
        # Lines for events older app versions wrote during the rollout. It
        # rescans from the first event: an event whose ID was taken before
        # the first scan passed it but that committed after has no lines
        # yet, and the scan reads only events without lines.
        unparsed |= await self._backfill()
        # Anchors on a type with unparsed events stay event anchors, so their
        # durations keep matching those events.
        return await workflow.execute_activity(
            move_case_duration_definitions_activity,
            arg=sorted(unparsed),
            start_to_close_timeout=timedelta(minutes=30),
            retry_policy=_RETRY_POLICY,
        )

    async def _backfill(self) -> set[CaseEventType]:
        """Run the backfill; returns the event types it couldn't parse
        some events of."""
        # Annotating the result keeps ``CaseEventChangeBackfillReport``'s module
        # passed through into the workflow sandbox so ``typing.get_type_hints``
        # can decode the activity payload.
        report: CaseEventChangeBackfillReport = await workflow.execute_activity(
            case_event_change_backfill_activity,
            start_to_close_timeout=timedelta(days=1),
            heartbeat_timeout=timedelta(minutes=5),
            retry_policy=_RETRY_POLICY,
        )
        if report.parse_failures:
            workflow.logger.warning(
                "Change line backfill skipped %d events it could not parse; "
                "anchors on their types stay event anchors: %s",
                report.parse_failures,
                dict(report.parse_failure_types),
            )
        workflow.logger.info("Backfilled change lines: %s", report)
        return set(report.parse_failure_types)
