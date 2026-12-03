"""Singleton Temporal workflow that provisions, tears down, and reconciles managed SNS topics.

Hosted on the shared background worker queue alongside ``TriggerEventDispatcher``.
When ``TRACECAT__MANAGED_SNS_ENABLED`` is false, the lifespan is never started
and the activities exit without touching AWS.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import timedelta
from typing import Literal

from temporalio import activity, workflow
from temporalio.client import Client
from temporalio.common import RetryPolicy, WorkflowIDConflictPolicy

with workflow.unsafe.imports_passed_through():
    from tracecat import config
    from tracecat.logger import logger
    from tracecat.triggers.managed_sns.client import Aioboto3ManagedSnsClient
    from tracecat.triggers.managed_sns.policy import ManagedSnsReconcileSummary
    from tracecat.triggers.managed_sns.service import ManagedSnsProvisioner

MANAGED_SNS_RECONCILER_ID = "managed-sns-reconciler"
_POLL_INTERVAL_SECONDS = 2.0
_PERIODIC_INTERVAL_SECONDS = 300.0
_RECONCILE_TIMEOUT_SECONDS = 30
_RETRY_DELAY_SECONDS = 30
_ENSURE_INTERVAL_SECONDS = 600
# Longer than worst-case single AWS call (2 attempts x 20s + backoff ~= 42s)
# so a slow AWS call cannot outlast the heartbeat timeout and spawn an overlap.
_HEARTBEAT_TIMEOUT = timedelta(seconds=120)
_THROTTLE_BACKOFF_INITIAL_SECONDS = 30
_THROTTLE_BACKOFF_MAX_SECONDS = 300
_ACTIVITY_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    maximum_interval=timedelta(seconds=60),
)

type ReconcileTrigger = Literal["work", "periodic", "disabled"]


@dataclass(frozen=True, slots=True)
class ReconcileBatchRequest:
    """Parameters for one ``reconcile_managed_sns_batch`` activity call."""

    include_periodic: bool = False
    ready_after_id: str | None = None


@activity.defn
async def wait_for_managed_sns_work() -> ReconcileTrigger:
    """Return ``work`` as soon as a pending/deleting source exists, or ``periodic`` after 5 minutes."""
    if not config.TRACECAT__MANAGED_SNS_ENABLED:
        return "disabled"
    provisioner = ManagedSnsProvisioner(
        client=Aioboto3ManagedSnsClient(),
        heartbeat=activity.heartbeat,
    )
    deadline = time.monotonic() + _PERIODIC_INTERVAL_SECONDS
    while True:
        if await provisioner.has_pending_work():
            return "work"
        if time.monotonic() >= deadline:
            return "periodic"
        activity.heartbeat()
        await asyncio.sleep(_POLL_INTERVAL_SECONDS)


@activity.defn
async def reconcile_managed_sns_batch(
    request: ReconcileBatchRequest | None = None,
) -> ManagedSnsReconcileSummary:
    """Process bounded batches of managed SNS provisioning, teardown, and convergence."""
    if not config.TRACECAT__MANAGED_SNS_ENABLED:
        return ManagedSnsReconcileSummary()
    req = request or ReconcileBatchRequest()
    ready_after_id = uuid.UUID(req.ready_after_id) if req.ready_after_id else None
    provisioner = ManagedSnsProvisioner(
        client=Aioboto3ManagedSnsClient(),
        heartbeat=activity.heartbeat,
    )
    summary = await provisioner.reconcile_work_batch()
    if req.include_periodic and not summary.throttled:
        summary = summary.merged(
            await provisioner.reconcile_converge_batch(ready_after_id=ready_after_id)
        )
    if summary.total_handled:
        logger.info(
            "Reconciled managed SNS event sources",
            provisioned=summary.provisioned,
            failed=summary.failed,
            retrying=summary.retrying,
            torn_down=summary.torn_down,
            repaired=summary.repaired,
            skipped=summary.skipped,
            throttled=summary.throttled,
            include_periodic=req.include_periodic,
        )
    return summary


@workflow.defn
class ManagedSnsReconciler:
    """Provision, tear down, and converge platform-owned SNS event sources."""

    @workflow.run
    async def run(self, ready_cursor: str | None = None) -> None:
        last_periodic_at = workflow.time()
        throttle_backoff_seconds = _THROTTLE_BACKOFF_INITIAL_SECONDS
        while not workflow.info().is_continue_as_new_suggested():
            if ready_cursor is not None:
                trigger: ReconcileTrigger = "periodic"
            else:
                trigger = await workflow.execute_activity(
                    wait_for_managed_sns_work,
                    start_to_close_timeout=timedelta(minutes=6),
                    heartbeat_timeout=_HEARTBEAT_TIMEOUT,
                    retry_policy=_ACTIVITY_RETRY_POLICY,
                )
            if trigger == "disabled":
                await workflow.sleep(timedelta(minutes=5))
                continue
            now = workflow.time()
            run_periodic = (
                trigger == "periodic"
                or ready_cursor is not None
                or (now - last_periodic_at) >= _PERIODIC_INTERVAL_SECONDS
            )
            summary = await workflow.execute_activity(
                reconcile_managed_sns_batch,
                ReconcileBatchRequest(
                    include_periodic=run_periodic,
                    ready_after_id=ready_cursor if run_periodic else None,
                ),
                start_to_close_timeout=timedelta(minutes=15),
                heartbeat_timeout=_HEARTBEAT_TIMEOUT,
                retry_policy=_ACTIVITY_RETRY_POLICY,
            )
            if summary.throttled:
                if run_periodic and summary.next_ready_cursor is not None:
                    ready_cursor = summary.next_ready_cursor
                await workflow.sleep(timedelta(seconds=throttle_backoff_seconds))
                throttle_backoff_seconds = min(
                    throttle_backoff_seconds * 2, _THROTTLE_BACKOFF_MAX_SECONDS
                )
            else:
                throttle_backoff_seconds = _THROTTLE_BACKOFF_INITIAL_SECONDS
                if run_periodic:
                    ready_cursor = summary.next_ready_cursor
                    if ready_cursor is None:
                        last_periodic_at = workflow.time()
        workflow.continue_as_new(ready_cursor)


async def ensure_managed_sns_reconciler(client: Client, task_queue: str) -> None:
    """Start the managed SNS reconciler unless it is already running."""
    handle = await client.start_workflow(
        ManagedSnsReconciler.run,
        id=MANAGED_SNS_RECONCILER_ID,
        task_queue=task_queue,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )
    description = await handle.describe()
    if description.task_queue == task_queue:
        return
    await handle.terminate(reason="Managed SNS reconciler moved to another task queue")
    logger.info("Replaced the managed SNS reconciler on a previous task queue")
    await client.start_workflow(
        ManagedSnsReconciler.run,
        id=MANAGED_SNS_RECONCILER_ID,
        task_queue=task_queue,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )


async def _keep_managed_sns_reconciler_running(client: Client, task_queue: str) -> None:
    """Re-check periodically so a stopped reconciler is started again."""
    while True:
        delay = _ENSURE_INTERVAL_SECONDS
        try:
            async with asyncio.timeout(_RECONCILE_TIMEOUT_SECONDS):
                await ensure_managed_sns_reconciler(client, task_queue)
        except Exception as exc:
            delay = _RETRY_DELAY_SECONDS
            logger.warning(
                "Failed to start the managed SNS reconciler; retrying in 30 seconds",
                error_type=type(exc).__name__,
            )
        await asyncio.sleep(delay)


@asynccontextmanager
async def managed_sns_reconciler_lifespan(
    client: Client, task_queue: str
) -> AsyncIterator[None]:
    """Keep the managed SNS reconciler running without delaying worker startup."""
    task = asyncio.create_task(_keep_managed_sns_reconciler_running(client, task_queue))
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
