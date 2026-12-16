"""Singleton Temporal workflow that drains the notification outbox.

Each background-worker replica starts the dispatcher on boot with
``USE_EXISTING``, so one run serves the whole deployment. The run long-polls
the outbox in an activity, fans out batches while rows are ready, and
continues as new when Temporal suggests it.
"""

import asyncio
import time
from contextlib import AbstractAsyncContextManager
from datetime import timedelta

from temporalio import activity, workflow
from temporalio.client import Client
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from tracecat.notifications.dispatch import dispatch_batch, sample_backlog
    from tracecat.temporal.singleton import (
        ensure_singleton_workflow,
        singleton_workflow_lifespan,
    )

NOTIFICATION_DISPATCHER_ID = "notification-dispatcher"
_POLL_INTERVAL_SECONDS = 1.0
_IDLE_RETURN_SECONDS = 300.0
_DISPATCH_BUDGET_SECONDS = 300.0
# Retry forever: a stopped dispatcher stops every notification. A failing row
# does not fail the batch, so this covers the batch itself failing, such as a
# database outage or a lost worker.
_ACTIVITY_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    maximum_interval=timedelta(seconds=30),
)


@activity.defn
async def wait_for_notification_outbox() -> bool:
    """Return True as soon as a row is ready, or False after 5 idle minutes.

    Waiting inside one heartbeating activity keeps the poll out of workflow
    history. Each poll also samples the backlog gauges.
    """
    deadline = time.monotonic() + _IDLE_RETURN_SECONDS
    while True:
        if await sample_backlog():
            return True
        if time.monotonic() >= deadline:
            return False
        activity.heartbeat()
        await asyncio.sleep(_POLL_INTERVAL_SECONDS)


@activity.defn
async def dispatch_notification_outbox_batch() -> int:
    """Fan out batches until none is ready or the time budget is spent.

    A row that fails is rescheduled on its own and never fails the activity.
    Returns how many rows were claimed.
    """
    deadline = time.monotonic() + _DISPATCH_BUDGET_SECONDS
    total = 0
    while time.monotonic() < deadline:
        claimed = await dispatch_batch(heartbeat=activity.heartbeat)
        total += claimed
        if claimed == 0:
            break
    return total


@workflow.defn
class NotificationDispatcher:
    """Fan committed notification outbox rows out to users' inboxes."""

    @workflow.run
    async def run(self) -> None:
        while not workflow.info().is_continue_as_new_suggested():
            has_rows = await workflow.execute_activity(
                wait_for_notification_outbox,
                start_to_close_timeout=timedelta(minutes=6),
                heartbeat_timeout=timedelta(seconds=60),
                retry_policy=_ACTIVITY_RETRY_POLICY,
            )
            if has_rows:
                await workflow.execute_activity(
                    dispatch_notification_outbox_batch,
                    start_to_close_timeout=timedelta(minutes=30),
                    heartbeat_timeout=timedelta(seconds=60),
                    retry_policy=_ACTIVITY_RETRY_POLICY,
                )
        workflow.continue_as_new()


async def ensure_notification_dispatcher(client: Client, task_queue: str) -> None:
    """Start the dispatcher unless it is already running. Safe on every replica."""
    await ensure_singleton_workflow(
        client,
        task_queue,
        run=NotificationDispatcher.run,
        workflow_id=NOTIFICATION_DISPATCHER_ID,
        name="notification dispatcher",
    )


def notification_dispatcher_lifespan(
    client: Client, task_queue: str
) -> AbstractAsyncContextManager[None]:
    """Keep the dispatcher running without delaying worker startup or shutdown."""
    return singleton_workflow_lifespan(
        # Looked up on each call, so tests can replace it.
        lambda: ensure_notification_dispatcher(client, task_queue),
        name="notification dispatcher",
    )
