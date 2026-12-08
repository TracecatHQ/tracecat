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
        await workflow.execute_activity(
            case_event_change_backfill_activity,
            start_to_close_timeout=timedelta(days=1),
            heartbeat_timeout=timedelta(minutes=5),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        return await workflow.execute_activity(
            move_case_duration_definitions_activity,
            start_to_close_timeout=timedelta(minutes=30),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )


@activity.defn
async def move_case_duration_definitions_activity() -> CaseDurationMoveReport:
    """Move every workspace's definitions with an unrestricted session."""
    from tracecat.cases.durations.move import move_definitions
    from tracecat.db.engine import get_async_session_bypass_rls_context_manager

    async with get_async_session_bypass_rls_context_manager() as session:
        return await move_definitions(session)
