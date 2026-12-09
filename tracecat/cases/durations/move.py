"""Start the move of stored duration definitions to change anchors.

The move runs once per deployment, after the change line backfill has
written lines for old case events (see
``tracecat.cases.durations.move_workflow``; the move itself is in
``tracecat.cases.durations.move_activities``). The background worker starts
it on startup (``case_duration_move_lifespan``) until a platform setting
records that it finished, so cloud and self-hosted deployments move without
an operator step.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import timedelta

from temporalio.client import Client
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy

from tracecat.cases.durations.conversion import move_state
from tracecat.cases.durations.move_workflow import CaseDurationMoveWorkflow
from tracecat.db.engine import get_async_session_bypass_rls_context_manager
from tracecat.logger import logger

MOVE_WORKFLOW_ID = "case-durations-change-anchor-move"
_START_RETRY_SECONDS = 300
_CHECK_INTERVAL_SECONDS = 3600
"""How often the worker checks that the move is running until it is done."""


async def start_move_unless_done(client: Client, task_queue: str) -> bool:
    """Start the move workflow, or join a running one, unless it finished.

    Returns:
        Whether a run is now going (started or joined).
    """
    async with get_async_session_bypass_rls_context_manager() as session:
        if (await move_state(session)).done:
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
