"""Keep one run of a long-lived background workflow alive.

Each worker replica asks Temporal to start the workflow under a fixed ID with
``USE_EXISTING``, so one run serves the whole deployment, and re-checks
periodically so a run that stopped is started again.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from typing import Any

from temporalio.client import Client
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.types import MethodAsyncNoParam

from tracecat.logger import logger

_RECONCILE_TIMEOUT_SECONDS = 30
_RETRY_DELAY_SECONDS = 30
_RECONCILE_INTERVAL_SECONDS = 600


async def ensure_singleton_workflow(
    client: Client,
    task_queue: str,
    *,
    run: MethodAsyncNoParam[Any, None],
    workflow_id: str,
    name: str,
) -> None:
    """Start the workflow unless it is already running. Safe on every replica.

    A run left on a queue that no longer has workers would never make
    progress, so it is replaced.
    """
    handle = await client.start_workflow(
        run,
        id=workflow_id,
        task_queue=task_queue,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )
    description = await handle.describe()
    if description.task_queue == task_queue:
        return
    await handle.terminate(reason=f"The {name} moved to another task queue")
    logger.info(f"Replaced the {name} on a previous task queue")
    await client.start_workflow(
        run,
        id=workflow_id,
        task_queue=task_queue,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )


async def _keep_running(ensure: Callable[[], Awaitable[None]], *, name: str) -> None:
    while True:
        delay = _RECONCILE_INTERVAL_SECONDS
        try:
            async with asyncio.timeout(_RECONCILE_TIMEOUT_SECONDS):
                await ensure()
        except Exception as exc:
            delay = _RETRY_DELAY_SECONDS
            logger.warning(
                f"Failed to start the {name}; retrying in 30 seconds",
                error_type=type(exc).__name__,
            )
        await asyncio.sleep(delay)


@asynccontextmanager
async def singleton_workflow_lifespan(
    ensure: Callable[[], Awaitable[None]], *, name: str
) -> AsyncIterator[None]:
    """Keep the workflow running without delaying worker startup or shutdown."""
    task = asyncio.create_task(_keep_running(ensure, name=name))
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
