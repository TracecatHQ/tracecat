"""Move stored duration definitions from event anchors to change anchors.

Runs once per deployment, after the change line backfill has written lines
for old case events (see ``tracecat.cases.durations.move_workflow``). The
background worker starts it on startup (``case_duration_move_lifespan``)
until a platform setting records that it finished, so cloud and self-hosted
deployments move without an operator step.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import timedelta

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.client import Client
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy

from tracecat.cases.durations.conversion import (
    convert_stored_definition,
    move_is_done,
    record_move_done,
)
from tracecat.cases.durations.move_workflow import CaseDurationMoveWorkflow
from tracecat.cases.durations.types import CaseDurationMoveReport
from tracecat.db.engine import get_async_session_bypass_rls_context_manager
from tracecat.db.models import CaseDurationDefinition
from tracecat.logger import logger

MOVE_WORKFLOW_ID = "case-durations-change-anchor-move"
_START_RETRY_SECONDS = 300
_LOCK_TIMEOUT = "1min"
_CHECK_INTERVAL_SECONDS = 3600
"""How often the worker checks that the move is running until it is done."""


async def move_definitions(session: AsyncSession) -> CaseDurationMoveReport:
    """Convert every workspace's value-change event anchors, and record that
    the move is done in the same transaction, so writes convert from then on.

    Needs a session that bypasses row-level security: it reads every
    workspace's definitions. Idempotent: anchors already converted, and
    anchors that stay event anchors, are left as they are. A definition that
    can't be read is logged and left as it is, so one bad row doesn't hold
    up every other workspace.
    """
    # Fail fast rather than wait on a long transaction; the activity retries.
    await session.execute(text(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'"))
    definitions = (
        await session.scalars(
            select(CaseDurationDefinition)
            .order_by(CaseDurationDefinition.workspace_id, CaseDurationDefinition.id)
            # Edits wait for the move to commit, so it overwrites none. An edit
            # that read the move as not done may still store an event anchor;
            # it computes the same way.
            .with_for_update()
        )
    ).all()
    moved = 0
    failed = 0
    for definition in definitions:
        try:
            if await convert_stored_definition(session, definition):
                moved += 1
        except ValueError as exc:
            failed += 1
            logger.warning(
                "Left a case duration definition unmoved",
                definition_id=str(definition.id),
                workspace_id=str(definition.workspace_id),
                error=str(exc),
            )
    await record_move_done(session)
    await session.commit()
    report = CaseDurationMoveReport(
        definitions_seen=len(definitions),
        definitions_moved=moved,
        definitions_failed=failed,
    )
    logger.info("Moved case duration definitions to change anchors", report=report)
    return report


async def start_move_unless_done(client: Client, task_queue: str) -> bool:
    """Start the move workflow, or join a running one, unless it finished.

    Returns:
        Whether a run is now going (started or joined).
    """
    async with get_async_session_bypass_rls_context_manager() as session:
        if await move_is_done(session):
            return False
    await client.start_workflow(
        CaseDurationMoveWorkflow.run,
        id=MOVE_WORKFLOW_ID,
        task_queue=task_queue,
        execution_timeout=timedelta(days=30),
        # A failed or timed-out run starts again on the next check; the
        # platform setting, not the workflow ID, says when it is finished.
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )
    return True


async def _keep_move_going(client: Client, task_queue: str) -> None:
    """Start the move, then check back until it is done, so a run that failed
    starts again without waiting for the next worker start."""
    while True:
        delay = _CHECK_INTERVAL_SECONDS
        try:
            if not await start_move_unless_done(client, task_queue):
                return
        except Exception as exc:
            delay = _START_RETRY_SECONDS
            logger.warning(
                "Failed to start the case duration move; retrying",
                retry_in_seconds=_START_RETRY_SECONDS,
                error_type=type(exc).__name__,
                error=str(exc),
            )
        await asyncio.sleep(delay)


@asynccontextmanager
async def case_duration_move_lifespan(
    client: Client, task_queue: str
) -> AsyncIterator[None]:
    """Start the move in the background without delaying worker startup."""
    task = asyncio.create_task(_keep_move_going(client, task_queue))
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
