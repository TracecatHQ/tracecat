"""Temporal activities for the ExecutorWorker.

These activities run on the 'shared-action-queue' and handle action execution
dispatched from DSL workflows.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from opentelemetry import metrics
from temporalio import activity
from temporalio.exceptions import ApplicationError, is_cancelled_exception
from temporalio.service import RPCError, RPCStatusCode
from tenacity import (
    AsyncRetrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from tracecat import config
from tracecat.admission import gate
from tracecat.admission.gate import Lease, NotAdmittedError
from tracecat.admission.leases import Waiter
from tracecat.admission.types import (
    ADMISSION_ACK_SIGNAL,
    ADMISSION_WAKE_SIGNAL,
    ConcurrencyResource,
    NotAdmitted,
    NotAdmittedReason,
)
from tracecat.auth.types import Role
from tracecat.authz.scopes import backfill_legacy_role_scopes
from tracecat.contexts import ctx_logger, ctx_role, ctx_run
from tracecat.dsl.action import materialize_context
from tracecat.dsl.schemas import RunActionInput
from tracecat.dsl.types import ActionErrorInfo
from tracecat.exceptions import ExecutionError, LoopExecutionError, RateLimitExceeded
from tracecat.executor.backends import get_executor_backend
from tracecat.executor.error_policy import (
    classify_execute_action_error,
    executor_backend_initialization_error_classification,
    result_persistence_error_classification,
)
from tracecat.executor.service import dispatch_action
from tracecat.logger import logger
from tracecat.observability.otel import platform_span, set_current_span_attributes
from tracecat.observability.sentry import capture_activity_failure
from tracecat.observability.types import PlatformErrorCapture
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorClassification,
    RuntimeErrorOwner,
)
from tracecat.storage.backends.s3 import S3ObjectStorage
from tracecat.storage.object import (
    ObjectStorage,
    StoredObject,
    action_key,
    get_object_storage,
)
from tracecat.storage.utils import (
    is_retryable_storage_transport_error,
    serialize_object,
)
from tracecat.temporal.errors import (
    activity_error_boundary,
    build_error_transport_detail,
    extract_error_capture,
    extract_error_classification,
    raise_application_error_from_classification,
)

_METER = metrics.get_meter("tracecat.executor")
_ACTIONS = _METER.create_counter(
    "executor.actions",
    description=(
        "Action activity attempts that returned or failed on this executor; "
        "Temporal retries count again."
    ),
)

LEASE_RENEW_INTERVAL_SECONDS: Final = 30
"""Longest gap between lease renewals; well under the 90 s lease expiry."""

ADMISSION_ACK_TIMEOUT_SECONDS: Final = 2.0
"""Ceiling for the admission signal; the run falls back to probe completion."""

ADMISSION_WAKE_TIMEOUT_SECONDS: Final = 2.0
"""Ceiling for waking a blocked run; the run falls back to its backoff timer."""

ADMISSION_WAKE_MAX_SKIPS: Final = 3
"""Closed runs a wake skips, popping the next waiter each time, before giving up."""

RESULT_STORE_RETRY_INITIAL_DELAY_SECONDS: Final = 1.0
"""Initial backoff before retrying a transient result-storage transport error."""

RESULT_STORE_RETRY_MAX_DELAY_SECONDS: Final = 30.0
"""Maximum backoff between transient result-storage transport retries."""

RESULT_STORE_RETRY_DEADLINE_MARGIN_SECONDS: Final = 15.0
"""Base headroom reserved before the activity deadline so retries fail cleanly."""

RESULT_STORE_RETRY_CLEANUP_SLACK_SECONDS: Final = 5.0
"""Extra headroom added above worst-case lease release + waiter wake cleanup."""


def _utc_now() -> datetime:
    """Return the current UTC timestamp (indirection for deterministic tests)."""
    return datetime.now(UTC)


async def _store_retry_sleep(delay: float) -> None:
    """Sleep between result-store retries (indirection for deterministic tests)."""
    await asyncio.sleep(delay)


def _store_retry_timeout(delay: float) -> asyncio.Timeout:
    """Bound one store attempt (indirection for deterministic tests)."""
    return asyncio.timeout(delay)


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _activity_deadline(info: activity.Info) -> datetime | None:
    """Return the earliest Temporal deadline for this activity attempt, if set."""
    deadlines: list[datetime] = []
    if info.start_to_close_timeout is not None:
        deadlines.append(_as_utc(info.started_time) + info.start_to_close_timeout)
    if info.schedule_to_close_timeout is not None:
        deadlines.append(_as_utc(info.scheduled_time) + info.schedule_to_close_timeout)
    return min(deadlines) if deadlines else None


def _store_retry_deadline_margin(lease: Lease | None) -> timedelta:
    """Return headroom before the activity deadline covering terminal cleanup.

    When a concurrency lease is held, ``_stop_heartbeat_and_release`` runs
    ``lease.release(pop_waiters=True)`` plus sequential ``_wake_waiters`` RPCs
    for each freed unit and up to ``ADMISSION_WAKE_MAX_SKIPS`` closed-run
    replacements (pop + signal). Reserve that worst-case cleanup budget plus
    slack so a terminal failure still returns before Temporal's deadline.
    """
    margin_seconds = RESULT_STORE_RETRY_DEADLINE_MARGIN_SECONDS
    if lease is not None:
        cleanup_worst_case = (
            gate.RELEASE_TIMEOUT_SECONDS
            + (lease.units + ADMISSION_WAKE_MAX_SKIPS) * ADMISSION_WAKE_TIMEOUT_SECONDS
            + ADMISSION_WAKE_MAX_SKIPS * ADMISSION_WAKE_TIMEOUT_SECONDS
        )
        margin_seconds = max(
            margin_seconds,
            cleanup_worst_case + RESULT_STORE_RETRY_CLEANUP_SLACK_SECONDS,
        )
    return timedelta(seconds=margin_seconds)


def _jittered_store_retry_delay(base_delay: float) -> float:
    """Return an equal-jitter backoff delay in ``[0.5 * base, base]`` seconds."""
    capped = min(base_delay, RESULT_STORE_RETRY_MAX_DELAY_SECONDS)
    return random.uniform(capped * 0.5, capped)


async def _store_result_with_retry(
    storage: ObjectStorage,
    *,
    key: str,
    result: Any,
    deadline: datetime | None,
    lease: Lease | None,
    log: Any,
) -> StoredObject:
    """Persist an action result, retrying transient storage transport failures.

    Retries stay inside the current activity attempt so an already-executed
    action is never re-dispatched for an object-storage blip. Non-transport
    errors, cancellations, and failures without enough time before the
    activity deadline margin raise immediately. Every write attempt is bounded
    by the remaining deadline budget so a stalled store cannot push past
    Temporal's activity timeout and replay the completed action.
    """
    cutoff = (
        deadline - _store_retry_deadline_margin(lease) if deadline is not None else None
    )
    attempt = 1
    base_delay = RESULT_STORE_RETRY_INITIAL_DELAY_SECONDS
    last_error: Exception | None = None
    serialized_for_retry: bytes | None = None
    while True:
        attempt_timeout: float | None = None
        if deadline is not None and cutoff is not None:
            now = _utc_now()
            remaining_before_cutoff = (cutoff - now).total_seconds()
            if remaining_before_cutoff > 0:
                attempt_timeout = remaining_before_cutoff
            elif attempt > 1:
                if last_error is None:
                    raise RuntimeError("Result store retry entered without prior error")
                log.warning(
                    "Result storage retry budget exhausted after backoff sleep",
                    store_attempt=attempt - 1,
                    remaining_before_cutoff_seconds=0.0,
                    error_type=type(last_error).__name__,
                )
                raise last_error
            else:
                # Action finished inside the cleanup margin (or under clock
                # skew / synthetic past started_time): only bound the first
                # write when positive time remains before the hard deadline,
                # never passing <= 0 to asyncio.timeout.
                remaining_before_deadline = (deadline - now).total_seconds()
                if remaining_before_deadline > 0:
                    attempt_timeout = remaining_before_deadline

        timeout_cm: asyncio.Timeout | None = None
        timed_out = False
        error: Exception
        try:
            if attempt_timeout is None:
                return await storage.store(key, result)
            async with _store_retry_timeout(attempt_timeout) as timeout_cm:
                # For S3ObjectStorage retries, serialize once on the default
                # cancellable thread pool and call store_serialized() directly
                # so retries never block behind run_blocking_rejoin_on_cancel.
                # Exact-type check keeps MagicMock/custom test doubles on store().
                if attempt > 1 and type(storage) is S3ObjectStorage:
                    if serialized_for_retry is None:
                        serialized_for_retry = await asyncio.to_thread(
                            serialize_object, result
                        )
                    return await storage.store_serialized(
                        key, result, serialized_for_retry
                    )
                return await storage.store(key, result)
        except TimeoutError as e:
            if (
                attempt_timeout is not None
                and timeout_cm is not None
                and timeout_cm.expired()
            ):
                terminal_error = last_error if last_error is not None else e
                log.warning(
                    "Result storage attempt exceeded activity deadline budget",
                    store_attempt=attempt,
                    timeout_seconds=round(attempt_timeout, 3),
                    error_type=type(terminal_error).__name__,
                )
                error = terminal_error
                timed_out = True
            else:
                error = e
        except Exception as e:
            error = e

        if timed_out:
            raise error

        if is_cancelled_exception(error) or not is_retryable_storage_transport_error(
            error
        ):
            raise error
        if cutoff is None:
            raise error
        remaining = (cutoff - _utc_now()).total_seconds()
        delay = _jittered_store_retry_delay(base_delay)
        if remaining <= 0 or delay > remaining:
            log.warning(
                "Result storage retry budget exhausted before activity deadline",
                store_attempt=attempt,
                remaining_before_cutoff_seconds=round(max(remaining, 0.0), 3),
                next_delay_seconds=round(delay, 3),
                error_type=type(error).__name__,
            )
            raise error
        log.warning(
            "Retrying action result storage after transient transport error",
            store_attempt=attempt,
            delay_seconds=round(delay, 3),
            remaining_before_cutoff_seconds=round(remaining, 3),
            error_type=type(error).__name__,
        )
        last_error = error
        await _store_retry_sleep(delay)
        attempt += 1
        base_delay = min(base_delay * 2, RESULT_STORE_RETRY_MAX_DELAY_SECONDS)


async def _heartbeat_loop(
    interval: float,
    task_ref: str,
    action_name: str,
    *,
    send_heartbeats: bool = True,
    renew: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """Send periodic heartbeats to Temporal, and renew a lease, until cancelled.

    Runs as a background asyncio task alongside the long-running
    dispatch_action() call. Cancelled by the caller when dispatch completes.
    Each tick heartbeats first, so a slow renewal never delays a heartbeat.
    ``renew`` must not raise.
    """
    elapsed = 0.0
    try:
        while True:
            await asyncio.sleep(interval)
            elapsed += interval
            if send_heartbeats:
                activity.heartbeat(f"{action_name} ({task_ref}): {elapsed:g}s elapsed")
            if renew is not None:
                await renew()
    except asyncio.CancelledError:
        pass


async def _ack_admission(info: activity.Info) -> None:
    """Tell a waiting run that its probe was admitted. Never raises."""
    if not info.workflow_id:
        return
    try:
        handle = activity.client().get_workflow_handle(
            info.workflow_id, run_id=info.workflow_run_id
        )
        async with asyncio.timeout(ADMISSION_ACK_TIMEOUT_SECONDS):
            await handle.signal(ADMISSION_ACK_SIGNAL, info.activity_id)
    except Exception as e:
        logger.warning(
            "concurrency.ack_failed",
            workflow_id=info.workflow_id,
            activity_id=info.activity_id,
            error=str(e),
        )


def _waiter(info: activity.Info) -> Waiter | None:
    """This attempt's run, to queue for a wake if it isn't admitted."""
    if not info.workflow_id or not info.workflow_run_id:
        return None
    return Waiter(workflow_id=info.workflow_id, run_id=info.workflow_run_id)


async def _wake_waiters(lease: Lease, waiters: list[Waiter]) -> None:
    """Signal runs blocked at the limit that this release freed units. Never raises.

    Each popped waiter corresponds to one freed unit and is attempted on its
    own bounded timeout, so one failed or slow signal never strands the other
    already-popped runs. Closed runs (``NOT_FOUND``) are replaced sequentially
    up to ``ADMISSION_WAKE_MAX_SKIPS`` total skips across this release.
    """
    skips = 0
    for waiter in waiters:
        current: Waiter | None = waiter
        while current is not None:
            handle = activity.client().get_workflow_handle(
                current.workflow_id, run_id=current.run_id
            )
            try:
                async with asyncio.timeout(ADMISSION_WAKE_TIMEOUT_SECONDS):
                    await handle.signal(ADMISSION_WAKE_SIGNAL)
                break
            except RPCError as e:
                # Closed or missing runs are NOT_FOUND; anything else is ambiguous.
                if e.status is not RPCStatusCode.NOT_FOUND:
                    logger.warning(
                        "concurrency.wake_failed",
                        org_id=str(lease.org_id),
                        resource=lease.resource.value,
                        workflow_id=current.workflow_id,
                        run_id=current.run_id,
                        error=str(e),
                    )
                    break
            except Exception as e:
                logger.warning(
                    "concurrency.wake_failed",
                    org_id=str(lease.org_id),
                    resource=lease.resource.value,
                    workflow_id=current.workflow_id,
                    run_id=current.run_id,
                    error=str(e),
                )
                break
            if skips >= ADMISSION_WAKE_MAX_SKIPS:
                break
            skips += 1
            try:
                async with asyncio.timeout(ADMISSION_WAKE_TIMEOUT_SECONDS):
                    current = await lease.store.pop_waiter(lease.org_id, lease.resource)
            except Exception as e:
                logger.warning(
                    "concurrency.wake_pop_failed",
                    org_id=str(lease.org_id),
                    resource=lease.resource.value,
                    error=str(e),
                )
                break


def _for_each_width() -> int:
    return max(1, config.TRACECAT__EXECUTOR_FOR_EACH_MAX_CONCURRENCY)


async def _stop_heartbeat_and_release(
    heartbeat_task: asyncio.Task[None] | None, lease: Lease | None
) -> None:
    """Stop heartbeats and renewal, release the lease, and wake a waiter (never raises)."""
    if heartbeat_task is not None:
        heartbeat_task.cancel()
        try:
            await heartbeat_task
        except asyncio.CancelledError:
            pass
    if lease is not None:
        if waiters := await lease.release(pop_waiters=True):
            await _wake_waiters(lease, waiters)


def _source_capture(
    error: Exception, classification: RuntimeErrorClassification, *, action_name: str
) -> PlatformErrorCapture | None:
    """Retain captures made before executor diagnostics severed raw causes."""
    if isinstance(error, ExecutionError):
        capture = error.sentry_capture
        if capture is not None and capture.classification == classification:
            return capture
        return None
    if isinstance(error, LoopExecutionError):
        failures: list[
            tuple[RuntimeErrorClassification, PlatformErrorCapture | None]
        ] = []
        for child in error.loop_errors:
            child_classification = classify_execute_action_error(
                child, action_name=action_name
            )
            capture = _source_capture(
                child, child_classification, action_name=action_name
            )
            failures.append((child_classification, capture))
        return PlatformErrorCapture.for_aggregate(classification, failures)
    return extract_error_capture(error, classification)


class ExecutorActivities:
    """Container for executor activities."""

    def __new__(cls) -> None:
        raise RuntimeError("This class should not be instantiated")

    @classmethod
    def get_activities(cls) -> list[Callable[..., Any]]:
        """Load and return all activities in the class."""
        return [
            fn
            for method_name in dir(cls)
            if hasattr(
                fn := getattr(cls, method_name),
                "__temporal_activity_definition",
            )
        ]

    @staticmethod
    @activity.defn
    async def execute_action_activity(
        input: RunActionInput, role: Role
    ) -> StoredObject | NotAdmitted:
        """Execute an action on the ExecutorWorker.

        This activity runs on 'shared-action-queue' and handles:
        - The organization's action concurrency limit (returns
          ``NotAdmitted``, having executed nothing, when it is full)
        - Rate limit retries (tenacity)
        - for_each loop execution (via dispatch_action)
        - Sandboxed action execution

        This replaces the HTTP-based run_action_activity from dsl/action.py.
        Secrets/variables are still handled inside the sandbox (Phase 2 will move them here).
        """
        ctx_run.set(input.run_context)
        # Backfill scopes for roles serialized before the RBAC migration.
        # Temporal history may contain Role objects with empty/None scopes.
        role = backfill_legacy_role_scopes(role)
        ctx_role.set(role)

        task = input.task
        environment = input.run_context.environment
        action_name = task.action

        log = logger.bind(
            task_ref=task.ref,
            action_name=action_name,
            wf_id=input.run_context.wf_id,
            role=role,
            environment=environment,
        )
        ctx_logger.set(log)

        act_info = activity.info()
        act_attempt = act_info.attempt
        set_current_span_attributes(
            {
                "tracecat.organization.id": role.organization_id,
                "tracecat.workspace.id": role.workspace_id,
                "tracecat.workflow.id": input.run_context.wf_id,
                "tracecat.workflow.execution.id": input.run_context.wf_exec_id,
                "tracecat.action.ref": task.ref,
                "tracecat.action.name": action_name,
                "temporal.activity.attempt": act_attempt,
                "temporal.task_queue": act_info.task_queue,
            }
        )
        log.debug(
            "Execute action activity details",
            task=task,
            attempt=act_attempt,
            retry_policy=task.retry_policy,
            input=input,
        )
        # Take the lease before any effect or S3 read, so not admitting is cheap.
        # Agent tool calls count against their own limit.
        lease: Lease | None = None
        if role.organization_id is not None:
            resource = (
                ConcurrencyResource.ACTIONS
                if input.agent_session_id is None
                else ConcurrencyResource.TOOL_CALLS
            )
            units = _for_each_width() if task.for_each else 1
            # Only single-unit action dispatches from a run that handles the
            # wake are queued. A wider for_each would be woken by every
            # one-unit release and bounce; it waits on its backoff timer.
            wake_on_release = (
                input.wake_on_release
                and resource is ConcurrencyResource.ACTIONS
                and units == 1
            )
            waiter = _waiter(act_info) if wake_on_release else None
            # Only the first attempt of an active probe dequeues on admission,
            # so a pre-block dispatch or Temporal retry never drops a blocked
            # sibling's waiter entry.
            dequeue_waiter = (
                waiter is not None and input.ack_admission and act_attempt == 1
            )
            try:
                lease = await gate.acquire(
                    org_id=role.organization_id,
                    resource=resource,
                    lease_id=gate.activity_lease_id(act_info),
                    units=units,
                    deadline=gate.activity_lease_deadline(
                        act_info,
                        fallback=timedelta(
                            seconds=config.TRACECAT__EXECUTOR_CLIENT_TIMEOUT
                            + config.TRACECAT__EXECUTOR_ACTIVITY_PLATFORM_TIMEOUT
                        ),
                    ),
                    waiter=waiter,
                    dequeue_waiter=dequeue_waiter,
                )
            except NotAdmittedError as e:
                return NotAdmitted(
                    resource=e.resource,
                    in_use=e.in_use,
                    limit=e.limit,
                    attempt=act_attempt,
                    reason=e.reason,
                    queued=(
                        waiter is not None and e.reason is NotAdmittedReason.AT_LIMIT
                    ),
                )

        heartbeat_interval = config.TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL
        send_heartbeats = heartbeat_interval > 0

        # Run a background heartbeat task for the full activity lifetime
        # (including tenacity backoff sleeps) so Temporal can detect a dead
        # worker without waiting for start_to_close_timeout. The same task
        # renews the lease, so it starts before materialization.
        heartbeat_task: asyncio.Task[None] | None = None
        if send_heartbeats or lease is not None:
            tick = (
                heartbeat_interval if send_heartbeats else LEASE_RENEW_INTERVAL_SECONDS
            )
            if lease is not None:
                tick = min(tick, LEASE_RENEW_INTERVAL_SECONDS)
            if send_heartbeats:
                activity.heartbeat(f"{action_name} ({task.ref}) starting")
            heartbeat_task = asyncio.create_task(
                _heartbeat_loop(
                    tick,
                    task.ref,
                    action_name,
                    send_heartbeats=send_heartbeats,
                    renew=lease.renew if lease is not None else None,
                )
            )

        try:
            if input.ack_admission:
                await _ack_admission(act_info)
            with platform_span("tracecat.action.materialize_inputs"):
                materialized_input = input.model_copy(
                    update={
                        "exec_context": await materialize_context(input.exec_context)
                    }
                )
        except BaseException as e:
            await _stop_heartbeat_and_release(heartbeat_task, lease)
            # Already classified at the materialization boundary; only count it.
            if isinstance(e, Exception) and not is_cancelled_exception(e):
                _ACTIONS.add(1, {"outcome": "failed"})
            raise

        try:
            with activity_error_boundary(
                executor_backend_initialization_error_classification
            ):
                backend = get_executor_backend()

            result: Any = None
            async for attempt_manager in AsyncRetrying(
                retry=retry_if_exception_type(RateLimitExceeded),
                stop=stop_after_attempt(20),
                wait=wait_exponential(min=4, max=300),
            ):
                with attempt_manager:
                    log.debug(
                        "Begin action attempt",
                        attempt_number=attempt_manager.retry_state.attempt_number,
                    )
                    with platform_span(
                        "tracecat.action.execute",
                        attributes={
                            "tracecat.action.ref": task.ref,
                            "tracecat.action.name": action_name,
                            "tracecat.retry.attempt": (
                                attempt_manager.retry_state.attempt_number
                            ),
                        },
                    ):
                        result = await dispatch_action(
                            backend=backend,
                            input=materialized_input,
                            max_concurrency=(
                                lease.units if lease is not None else None
                            ),
                        )

            if send_heartbeats:
                activity.heartbeat(
                    f"{action_name} ({task.ref}) completed, storing result"
                )

            # Always wrap result in StoredObject envelope
            # - get_object_storage() returns S3ObjectStorage when externalization is enabled
            #   (externalizes if above threshold), else InlineObjectStorage (always inline)
            key = action_key(
                workspace_id=str(role.workspace_id),
                wf_exec_id=input.run_context.wf_exec_id,
                stream_id=input.stream_id,
                ref=task.ref,
            )
            with platform_span("tracecat.action.store_result"):
                with activity_error_boundary(result_persistence_error_classification):
                    stored = await _store_result_with_retry(
                        get_object_storage(),
                        key=key,
                        result=result,
                        deadline=_activity_deadline(act_info),
                        lease=lease,
                        log=log,
                    )
            _ACTIONS.add(1, {"outcome": "succeeded"})
            return stored
        except Exception as e:
            if is_cancelled_exception(e):
                raise
            _ACTIONS.add(1, {"outcome": "failed"})
            classification = classify_execute_action_error(e, action_name=action_name)
            log.bind(
                error_owner=classification.owner,
                error_kind=classification.kind,
                cause_type=classification.cause_type,
            ).log(
                "ERROR"
                if classification.owner is RuntimeErrorOwner.PLATFORM
                else "INFO",
                "Action execution failed",
            )
            # Preserve the Temporal metadata an already-classified failure carried:
            # its own details survive only when it was explicitly classified, and a
            # requested retry delay applies only to a retryable disposition.
            if isinstance(e, ApplicationError):
                detail_type = e.type or e.__class__.__name__
                details = tuple(e.details) if extract_error_classification(e) else ()
                next_retry_delay = e.next_retry_delay
            else:
                detail_type = e.__class__.__name__
                details = ()
                next_retry_delay = None
            err_info = ActionErrorInfo(
                ref=task.ref,
                message=classification.message,
                type=detail_type,
                attempt=act_attempt,
                stream_id=input.stream_id,
            )
            raise_application_error_from_classification(
                classification,
                build_error_transport_detail(classification, err_info),
                *details,
                capture=(
                    _source_capture(e, classification, action_name=action_name)
                    or capture_activity_failure(e, classification)
                ),
                next_retry_delay=(
                    next_retry_delay
                    if classification.retry_disposition is RetryDisposition.RETRYABLE
                    else None
                ),
            )
        finally:
            await _stop_heartbeat_and_release(heartbeat_task, lease)
