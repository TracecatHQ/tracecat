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
    from tracecat.cases.change_line_backfill.workflow import (
        case_event_change_backfill_activity,
    )
    from tracecat.cases.durations.types import CaseDurationMoveReport


@workflow.defn
class CaseDurationMoveWorkflow:
    """Backfill change lines for old events, then move definitions."""

    @workflow.run
    async def run(self) -> CaseDurationMoveReport:
        await self._backfill()
        report = await workflow.execute_activity(
            move_case_duration_definitions_activity,
            start_to_close_timeout=timedelta(minutes=30),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        # Older app versions may still write events without change lines
        # while a deployment rolls out. Give them time to finish, then
        # backfill again: moved definitions read those lines.
        await workflow.sleep(timedelta(hours=1))
        await self._backfill()
        await workflow.execute_activity(
            finish_case_duration_move_activity,
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        return report

    async def _backfill(self) -> None:
        backfill = await workflow.execute_activity(
            case_event_change_backfill_activity,
            start_to_close_timeout=timedelta(days=1),
            heartbeat_timeout=timedelta(minutes=5),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        workflow.logger.info("Backfilled change lines: %s", backfill)


@activity.defn
async def move_case_duration_definitions_activity() -> CaseDurationMoveReport:
    """Move every workspace's definitions with an unrestricted session."""
    from tracecat.cases.durations.move import move_definitions
    from tracecat.db.engine import get_async_session_bypass_rls_context_manager

    async with get_async_session_bypass_rls_context_manager() as session:
        return await move_definitions(session)


@activity.defn
async def finish_case_duration_move_activity() -> None:
    """Record that the move finished, after both backfills."""
    from tracecat.cases.durations.move import mark_move_done
    from tracecat.db.engine import get_async_session_bypass_rls_context_manager

    async with get_async_session_bypass_rls_context_manager() as session:
        await mark_move_done(session)
