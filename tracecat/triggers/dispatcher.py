"""Singleton Temporal workflow that drains the trigger event outbox.

Hosted like the case trigger dispatcher: each background-worker replica starts
it on boot with ``USE_EXISTING``, so one run serves the deployment. The run
long-polls the outbox in an activity, then dispatches batches in one activity
while rows are ready, several at once, and continues as new when Temporal
suggests it. A worker lost mid-batch costs only a lease: the batches in hand
become ready again after 60 seconds; earlier batches already finished.
"""

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import timedelta

from temporalio import activity, workflow
from temporalio.client import Client
from temporalio.common import RetryPolicy, WorkflowIDConflictPolicy

with workflow.unsafe.imports_passed_through():
    from tracecat import config
    from tracecat.db.engine import get_async_session_bypass_rls_context_manager
    from tracecat.logger import logger
    from tracecat.triggers.dispatch import (
        MAX_CONCURRENT_AGENT_STARTS,
        TriggerOutboxDispatcher,
        read_backlog,
        record_backlog,
    )
    from tracecat.triggers.dispatch_types import Backlog, ClaimedBatch

TRIGGER_EVENT_DISPATCHER_ID = "trigger-event-dispatcher"
_POLL_INTERVAL_SECONDS = 1.0
_IDLE_RETURN_SECONDS = 300.0
_STOPPED_COUNT_INTERVAL_SECONDS = 60.0
# When this worker last counted stopped rows. Kept across activity calls: the
# wait and the dispatch activity both sample, and a per-call timer would count
# on every call while rows keep arriving.
_stopped_counted_at: float | None = None
_RECONCILE_TIMEOUT_SECONDS = 30
_RETRY_DELAY_SECONDS = 30
_RECONCILE_INTERVAL_SECONDS = 600
_BATCHES_IN_FLIGHT = config.TRACECAT__TRIGGER_DISPATCH_BATCHES_IN_FLIGHT
_DISPATCH_BUDGET_SECONDS = 300.0
"""No new batch is claimed after this. Batches in hand still finish; a batch
stops starting targets after 5 minutes (``BATCH_START_DEADLINE_SECONDS``) and a
start gives up after 30 seconds, so the activity ends within about 11 minutes,
well inside its 30-minute timeout."""
_HEARTBEAT_TIMEOUT = timedelta(seconds=60)
# Retry forever: a stopped dispatcher stops every trigger. Failing rows do not
# fail a batch, so this covers the batch itself failing (a database outage, a
# lost worker); the cap keeps recovery within seconds.
_ACTIVITY_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    maximum_interval=timedelta(seconds=30),
)


async def _sample_backlog() -> Backlog:
    """Read and record the alert inputs; stopped rows at most once a minute."""
    global _stopped_counted_at
    now = time.monotonic()
    count_stopped = (
        _stopped_counted_at is None
        or now - _stopped_counted_at >= _STOPPED_COUNT_INTERVAL_SECONDS
    )
    async with get_async_session_bypass_rls_context_manager() as session:
        backlog = await read_backlog(session, count_stopped=count_stopped)
    if count_stopped:
        _stopped_counted_at = now
    record_backlog(backlog)
    return backlog


@activity.defn
async def wait_for_trigger_events() -> bool:
    """Return True as soon as a row is ready, or False after 5 idle minutes.

    Each poll also records the oldest ready row's wait, and once a minute the
    stopped rows, so the alert inputs stay current while the outbox is idle.
    """
    deadline = time.monotonic() + _IDLE_RETURN_SECONDS
    while True:
        backlog = await _sample_backlog()
        if backlog.has_ready_rows:
            return True
        if time.monotonic() >= deadline:
            return False
        activity.heartbeat()
        await asyncio.sleep(_POLL_INTERVAL_SECONDS)


# The activity's name predates the loop. Renaming it would make histories
# recorded before the loop fail to replay.
async def _run_batch(
    dispatcher: TriggerOutboxDispatcher,
    batch: ClaimedBatch,
    lanes: asyncio.Semaphore,
    in_flight: set[int],
) -> None:
    """Start and finish one claimed batch, then free its lane and its rows."""
    try:
        result = await dispatcher.run(batch)
    finally:
        in_flight.difference_update(row.id for row in batch.rows)
        lanes.release()
    if not result.claimed:
        return
    logger.info(
        "Dispatched trigger events",
        picked=result.picked,
        claimed=result.claimed,
        delivered=result.delivered,
        retrying=result.retrying,
        stopped=result.stopped,
        partial=result.partial,
        undelivered=result.undelivered,
    )


@activity.defn(name="dispatch_trigger_event_batch")
async def dispatch_trigger_events() -> int:
    """Dispatch batches while rows are ready and return how many rows it claimed.

    Batches are claimed one at a time, and up to
    ``TRACECAT__TRIGGER_DISPATCH_BATCHES_IN_FLIGHT`` of them start their
    targets at once: the next claim runs while earlier batches' starts are
    still in flight, so a batch's slowest start no longer holds up the next.
    A claimed row is no longer ready, so each claim takes rows no batch in
    flight holds.

    Each batch picks again, taking every workspace's oldest ready rows in turn,
    so a row that becomes ready in a quiet workspace waits for at most the
    batches in hand, however large another workspace's backlog is. The
    activity stops claiming when a pick finds nothing ready or after the time
    budget, and returns once the batches in flight finish; while rows remain,
    the workflow's next wait returns at once and the next activity carries on.

    A row whose starts fail is left with its error and a backoff; it does not
    fail the activity, so retry backoff never delays healthy rows.
    """
    deadline = time.monotonic() + _DISPATCH_BUDGET_SECONDS
    claimed = 0
    claims = 0
    sampled_at = time.monotonic()
    lanes = asyncio.Semaphore(_BATCHES_IN_FLIGHT)
    in_flight: set[int] = set()
    agent_slots = asyncio.Semaphore(MAX_CONCURRENT_AGENT_STARTS)
    try:
        async with asyncio.TaskGroup() as batches:
            while True:
                await lanes.acquire()
                if claims:
                    # Keep the alert inputs current while a backlog drains, at
                    # the idle poll's rate. Sampled before the deadline check,
                    # so nothing awaited sits between the check and the claim.
                    if time.monotonic() - sampled_at >= _POLL_INTERVAL_SECONDS:
                        sampled_at = time.monotonic()
                        await _sample_backlog()
                    if time.monotonic() >= deadline:
                        lanes.release()
                        break
                activity.heartbeat()
                # A new dispatcher per batch, so each batch reads entitlements
                # afresh. Agent starts share one limit across the batches.
                dispatcher = TriggerOutboxDispatcher(
                    heartbeat=activity.heartbeat, agent_slots=agent_slots
                )
                # A batch can outlast its lease; its rows are not claimed
                # again while it runs.
                batch = await dispatcher.claim(skip=in_flight)
                claims += 1
                if not batch.picked:
                    lanes.release()
                    break
                claimed += len(batch.rows)
                in_flight.update(row.id for row in batch.rows)
                batches.create_task(_run_batch(dispatcher, batch, lanes, in_flight))
    except ExceptionGroup as group:
        # A failed batch fails the activity with its own error, as before.
        raise group.exceptions[0] from group
    return claimed


@workflow.defn
class TriggerEventDispatcher:
    """Start the runs that committed trigger outbox rows wait for."""

    @workflow.run
    async def run(self) -> None:
        while not workflow.info().is_continue_as_new_suggested():
            has_rows = await workflow.execute_activity(
                wait_for_trigger_events,
                start_to_close_timeout=timedelta(minutes=6),
                heartbeat_timeout=_HEARTBEAT_TIMEOUT,
                retry_policy=_ACTIVITY_RETRY_POLICY,
            )
            if has_rows:
                # Bounded by the dispatch budget; heartbeats before every
                # batch and every start detect a dead worker.
                await workflow.execute_activity(
                    dispatch_trigger_events,
                    start_to_close_timeout=timedelta(minutes=30),
                    heartbeat_timeout=_HEARTBEAT_TIMEOUT,
                    retry_policy=_ACTIVITY_RETRY_POLICY,
                )
        workflow.continue_as_new()


async def ensure_trigger_event_dispatcher(client: Client, task_queue: str) -> None:
    """Start the dispatcher unless it is already running. Safe on every replica.

    A run left on a queue that no longer has workers would never make
    progress, so it is replaced. Dispatch is idempotent: the new run picks up
    every pending row.
    """
    handle = await client.start_workflow(
        TriggerEventDispatcher.run,
        id=TRIGGER_EVENT_DISPATCHER_ID,
        task_queue=task_queue,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )
    description = await handle.describe()
    if description.task_queue == task_queue:
        return
    await handle.terminate(
        reason="Trigger event dispatcher moved to another task queue"
    )
    logger.info("Replaced the trigger event dispatcher on a previous task queue")
    await client.start_workflow(
        TriggerEventDispatcher.run,
        id=TRIGGER_EVENT_DISPATCHER_ID,
        task_queue=task_queue,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )


async def _keep_trigger_event_dispatcher_running(
    client: Client, task_queue: str
) -> None:
    """Re-check periodically, so a dispatcher that stopped is started again."""
    while True:
        delay = _RECONCILE_INTERVAL_SECONDS
        try:
            async with asyncio.timeout(_RECONCILE_TIMEOUT_SECONDS):
                await ensure_trigger_event_dispatcher(client, task_queue)
        except Exception as exc:
            delay = _RETRY_DELAY_SECONDS
            logger.warning(
                "Failed to start the trigger event dispatcher; retrying in 30 seconds",
                error_type=type(exc).__name__,
            )
        await asyncio.sleep(delay)


@asynccontextmanager
async def trigger_event_dispatcher_lifespan(
    client: Client, task_queue: str
) -> AsyncIterator[None]:
    """Keep the dispatcher running without delaying worker startup or shutdown."""
    task = asyncio.create_task(
        _keep_trigger_event_dispatcher_running(client, task_queue)
    )
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
