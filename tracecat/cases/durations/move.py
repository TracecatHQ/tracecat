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

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.client import Client
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy

from tracecat.cases.durations.conversion import convert_stored_definition
from tracecat.cases.durations.move_workflow import CaseDurationMoveWorkflow
from tracecat.cases.durations.types import CaseDurationMoveReport
from tracecat.db.engine import get_async_session_bypass_rls_context_manager
from tracecat.db.models import CaseDurationDefinition, PlatformSetting
from tracecat.logger import logger

MOVE_DONE_SETTING_KEY = "case_durations.change_anchor_move.v1"
"""Platform setting written when every stored definition has moved."""
MOVE_WORKFLOW_ID = "case-durations-change-anchor-move"
_START_RETRY_SECONDS = 300


async def move_is_done(session: AsyncSession) -> bool:
    """Whether stored definitions already moved to change anchors."""
    return (
        await session.scalar(
            select(PlatformSetting.id).where(
                PlatformSetting.key == MOVE_DONE_SETTING_KEY
            )
        )
    ) is not None


async def move_definitions(session: AsyncSession) -> CaseDurationMoveReport:
    """Convert every workspace's value-change event anchors.

    Needs a session that bypasses row-level security: it reads every
    workspace's definitions. Idempotent: anchors already converted, and
    anchors that stay event anchors, are left as they are. A definition that
    can't be read is logged and left as it is, so one bad row doesn't hold
    up every other workspace.
    """
    definitions = (
        await session.scalars(
            select(CaseDurationDefinition).order_by(
                CaseDurationDefinition.workspace_id, CaseDurationDefinition.id
            )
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
    await session.commit()
    report = CaseDurationMoveReport(
        definitions_seen=len(definitions),
        definitions_moved=moved,
        definitions_failed=failed,
    )
    logger.info("Moved case duration definitions to change anchors", report=report)
    return report


async def mark_move_done(session: AsyncSession) -> None:
    """Record that the move finished, so the background worker skips it."""
    await session.execute(
        insert(PlatformSetting)
        .values(key=MOVE_DONE_SETTING_KEY, value=b"true", value_type="bool")
        .on_conflict_do_nothing(index_elements=[PlatformSetting.key])
    )
    await session.commit()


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
        execution_timeout=timedelta(days=5),
        # A failed run starts again on a later worker start; the platform
        # setting, not the workflow ID, says when it is finished for good.
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )
    return True


async def _start_move(client: Client, task_queue: str) -> None:
    while True:
        try:
            await start_move_unless_done(client, task_queue)
            return
        except Exception as exc:
            logger.warning(
                "Failed to start the case duration move; retrying in 5 minutes",
                error_type=type(exc).__name__,
                error=str(exc),
            )
        await asyncio.sleep(_START_RETRY_SECONDS)


@asynccontextmanager
async def case_duration_move_lifespan(
    client: Client, task_queue: str
) -> AsyncIterator[None]:
    """Start the move in the background without delaying worker startup."""
    task = asyncio.create_task(_start_move(client, task_queue))
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
