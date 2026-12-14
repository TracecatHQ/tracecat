"""Singleton Temporal workflow that drains the case trigger outbox.

Each background-worker replica starts the dispatcher on boot with
``USE_EXISTING``, so one run serves the whole deployment. The run long-polls
the outbox in an activity, dispatches a batch when rows exist, and continues
as new when Temporal suggests it.
"""

import asyncio
import time
from contextlib import AbstractAsyncContextManager
from datetime import timedelta

from temporalio import activity, workflow
from temporalio.client import Client
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError

with workflow.unsafe.imports_passed_through():
    from tracecat import config
    from tracecat.cases.triggers.dispatch import (
        CaseTriggerOutboxDispatcher,
        CaseTriggerRetryNotRecordedError,
        list_outbox_row_ids,
        outbox_has_rows,
    )
    from tracecat.logger import logger
    from tracecat.temporal.singleton import (
        ensure_singleton_workflow,
        singleton_workflow_lifespan,
    )

CASE_TRIGGER_DISPATCHER_ID = "case-trigger-dispatcher"
_POLL_INTERVAL_SECONDS = 1.0
_IDLE_RETURN_SECONDS = 300.0
# Retry forever: a stopped dispatcher stops every case trigger. A failing row
# does not fail the batch, so this covers the batch itself failing, such as a
# database outage or a lost worker; the cap keeps recovery within seconds.
_ACTIVITY_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    maximum_interval=timedelta(seconds=30),
)


@activity.defn
async def wait_for_case_trigger_outbox() -> bool:
    """Return True as soon as outbox rows exist, or False after 5 idle minutes.

    Waiting inside one heartbeating activity keeps the poll out of workflow
    history; Temporal retries it only if the worker dies. While case triggers
    are disabled, queued rows wait and the dispatcher stays idle.
    """
    deadline = time.monotonic() + _IDLE_RETURN_SECONDS
    while True:
        if config.TRACECAT__CASE_TRIGGERS_ENABLED and await outbox_has_rows():
            return True
        if time.monotonic() >= deadline:
            return False
        activity.heartbeat()
        await asyncio.sleep(_POLL_INTERVAL_SECONDS)


@activity.defn
async def dispatch_case_trigger_outbox_batch() -> int:
    """Dispatch the next outbox rows and return how many were dispatched.

    Up to ``TRACECAT__CASE_TRIGGER_DISPATCH_CONCURRENCY`` rows are dispatched
    at once, each committing on its own, so one failing row does not hold back
    or cancel the rest. A row that fails stays queued and sits out batches for
    ``OUTBOX_RETRY_DELAY``; it does not fail the activity, so the activity's
    retry backoff never delays healthy rows. The activity fails when the batch
    itself cannot run, or, once every row was tried, when a failed row's retry
    delay could not be recorded. Heartbeats carry the number of rows finished
    so far.
    """
    if not config.TRACECAT__CASE_TRIGGERS_ENABLED:
        return 0
    finished = 0
    unrecorded = 0
    dispatcher = CaseTriggerOutboxDispatcher(
        heartbeat=lambda: activity.heartbeat(finished)
    )
    row_ids = await list_outbox_row_ids()
    slots = asyncio.Semaphore(config.TRACECAT__CASE_TRIGGER_DISPATCH_CONCURRENCY)

    async def dispatch(row_id: int) -> bool:
        nonlocal finished, unrecorded
        async with slots:
            activity.heartbeat(finished)
            try:
                await dispatcher.dispatch_row(row_id)
            except CaseTriggerRetryNotRecordedError as e:
                unrecorded += 1
                logger.warning(
                    "Failed to record a case trigger outbox row's retry delay",
                    outbox_row=row_id,
                    error_type=type(e.__cause__).__name__,
                )
                return False
            except Exception as e:
                logger.warning(
                    "Failed to dispatch case trigger outbox row",
                    outbox_row=row_id,
                    error_type=type(e).__name__,
                    error=str(e),
                )
                return False
            finally:
                finished += 1
            return True

    # A row's own failure is caught in dispatch(); anything else escaping a
    # task cancels the rest, so no row keeps running after the activity ends.
    async with asyncio.TaskGroup() as tasks:
        dispatched = [tasks.create_task(dispatch(row_id)) for row_id in row_ids]
    if unrecorded:
        raise ApplicationError(
            f"{unrecorded} failed case trigger outbox rows could not record "
            "their retry delay",
            type="CaseTriggerDispatchError",
        )
    return sum(task.result() for task in dispatched)


@workflow.defn
class CaseTriggerDispatcher:
    """Start case-triggered runs for committed outbox rows."""

    @workflow.run
    async def run(self) -> None:
        while not workflow.info().is_continue_as_new_suggested():
            has_rows = await workflow.execute_activity(
                wait_for_case_trigger_outbox,
                start_to_close_timeout=timedelta(minutes=6),
                heartbeat_timeout=timedelta(seconds=60),
                retry_policy=_ACTIVITY_RETRY_POLICY,
            )
            if has_rows:
                # Heartbeats before every start detect a dead worker; the long
                # overall timeout only has to fit a batch of slow starts.
                await workflow.execute_activity(
                    dispatch_case_trigger_outbox_batch,
                    start_to_close_timeout=timedelta(hours=1),
                    heartbeat_timeout=timedelta(seconds=60),
                    retry_policy=_ACTIVITY_RETRY_POLICY,
                )
        workflow.continue_as_new()


async def ensure_case_trigger_dispatcher(client: Client, task_queue: str) -> None:
    """Start the dispatcher unless it is already running. Safe on every replica.

    Dispatch is idempotent: a replacement run picks up every pending row.
    """
    await ensure_singleton_workflow(
        client,
        task_queue,
        run=CaseTriggerDispatcher.run,
        workflow_id=CASE_TRIGGER_DISPATCHER_ID,
        name="case trigger dispatcher",
    )


def case_trigger_dispatcher_lifespan(
    client: Client, task_queue: str
) -> AbstractAsyncContextManager[None]:
    """Keep the dispatcher running without delaying worker startup or shutdown."""
    return singleton_workflow_lifespan(
        # Looked up on each call, so tests can replace it.
        lambda: ensure_case_trigger_dispatcher(client, task_queue),
        name="case trigger dispatcher",
    )
