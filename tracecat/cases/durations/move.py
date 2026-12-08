"""Move stored duration definitions from event anchors to change anchors.

Runs once per deployment, after the change line backfill has written lines
for old case events (see ``tracecat.cases.durations.move_workflow``). The
background worker starts it on startup (``case_duration_move_lifespan``)
until a platform setting records that it finished, so cloud and self-hosted
deployments move without an operator step.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.client import Client
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy

from tracecat.auth.types import system_role
from tracecat.cases.durations.move_workflow import CaseDurationMoveWorkflow
from tracecat.cases.durations.service import CaseDurationDefinitionService
from tracecat.cases.durations.types import CaseDurationMoveReport
from tracecat.db.engine import get_async_session_bypass_rls_context_manager
from tracecat.db.models import CaseDurationDefinition, PlatformSetting, Workspace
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
    """Convert every workspace's value-change event anchors, then mark done.

    Needs a session that bypasses row-level security: it reads every
    workspace's definitions. Idempotent: anchors already converted, and
    anchors that stay event anchors, are left as they are.
    """
    rows = await session.execute(
        select(CaseDurationDefinition, Workspace.organization_id)
        .join(Workspace, Workspace.id == CaseDurationDefinition.workspace_id)
        .order_by(CaseDurationDefinition.workspace_id, CaseDurationDefinition.id)
    )
    definitions_seen = 0
    definitions_moved = 0
    services: dict[uuid.UUID, CaseDurationDefinitionService] = {}
    for definition, organization_id in rows.tuples().all():
        definitions_seen += 1
        service = services.get(definition.workspace_id)
        if service is None:
            role = system_role().model_copy(
                update={
                    "workspace_id": definition.workspace_id,
                    "organization_id": organization_id,
                }
            )
            service = CaseDurationDefinitionService(session, role=role)
            services[definition.workspace_id] = service
        if await service.convert_stored_anchors(definition):
            definitions_moved += 1
    await session.execute(
        insert(PlatformSetting)
        .values(key=MOVE_DONE_SETTING_KEY, value=b"true", value_type="bool")
        .on_conflict_do_nothing(index_elements=[PlatformSetting.key])
    )
    await session.commit()
    return CaseDurationMoveReport(
        definitions_seen=definitions_seen, definitions_moved=definitions_moved
    )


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
        execution_timeout=timedelta(days=2),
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
