"""Admission gate: take a concurrency lease before any effect.

The gate never waits for capacity. It admits or raises ``NotAdmittedError``.
Lease Redis I/O, its attempt timeout, and its loop-lag check run on a dedicated
background asyncio thread so stalls on the executor's main event loop do not
look like Redis outages. When the store still gives no answer, the gate tells
two cases apart:

- **Redis outage**: Redis returns an error, or times out while the I/O thread's
  event loop is responsive. The gate retries for about 2 s, then lets the work
  run uncounted (fail open) and logs it. After ``BREAKER_FAILURE_THRESHOLD``
  consecutive fail-open outages, the gate opens a pod-wide breaker that skips
  Redis in this process for ``BREAKER_SECONDS``.
- **Local overload**: Redis times out while the I/O thread's event loop is
  lagging, or its connection pool is exhausted. Redis is likely fine; this
  process is overloaded. The gate doesn't retry: it releases any lease the
  attempt may hold (bounded by ``RELEASE_TIMEOUT_SECONDS``) and raises a
  deferred ``NotAdmittedError``. An exhausted pool never sent the acquire, so
  there is nothing to release and the gate adds no call to that pool. The
  breaker is left alone.

A failed limit lookup never fails open: the gate serves a recently cached
limit or defers.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from temporalio import activity

from tracecat import config
from tracecat.admission.leases import (
    LEASE_STORE_POOL_WAIT_TIMEOUT_SECONDS,
    MAX_LEASE_TTL_SECONDS,
    LeasePoolExhaustedError,
    LeaseStore,
    ThreadedLeaseStore,
    Waiter,
    current_io_loop_lag_seconds,
    ensure_lease_store_runtime,
)
from tracecat.admission.limits import LimitUnavailableError, resolve_limit
from tracecat.admission.metrics import AdmissionOutcome, record_outcome
from tracecat.admission.types import (
    UNKNOWN_COUNT,
    Admitted,
    AttemptResult,
    Busy,
    ConcurrencyResource,
    Deferred,
    NotAdmittedReason,
    Unenforced,
)
from tracecat.feature_flags import FeatureFlag, is_feature_enabled
from tracecat.identifiers import OrganizationID
from tracecat.logger import logger
from tracecat.observability.loop_lag import LoopLagSampler
from tracecat.observability.loop_lag import sampler as loop_lag

FAIL_OPEN_AFTER_SECONDS: Final = 2.0
"""How long the gate retries an unavailable store before it fails open."""

ATTEMPT_TIMEOUT_SECONDS: Final = 1.0
"""Ceiling for one Redis acquire attempt; the limit lookup has its own."""

RETRY_BACKOFF_SECONDS: Final = 0.25
"""First pause between attempts; doubles each attempt."""

BREAKER_SECONDS: Final = 30.0
"""After consecutive fail-open outages, skip the store for this long in this process."""

BREAKER_FAILURE_THRESHOLD: Final = 3
"""Consecutive fail-open outages required before opening the pod-wide breaker."""

RENEW_TIMEOUT_SECONDS: Final = 2.0
RELEASE_TIMEOUT_SECONDS: Final = 2.0

_breaker_open_until: float = 0.0
_consecutive_failures: int = 0


class NotAdmittedError(Exception):
    """The attempt executed nothing and should be tried again later.

    ``reason`` is ``AT_LIMIT`` when the organization is at its limit. For a
    deferral without an answer from Redis, ``in_use`` and ``limit`` are
    ``UNKNOWN_COUNT``.
    """

    def __init__(
        self,
        *,
        resource: ConcurrencyResource,
        in_use: int,
        limit: int,
        reason: NotAdmittedReason = NotAdmittedReason.AT_LIMIT,
    ) -> None:
        if reason is NotAdmittedReason.AT_LIMIT:
            message = (
                f"Organization is at its {resource.value} concurrency limit "
                f"({in_use}/{limit} in use)"
            )
        else:
            message = f"Admission for {resource.value} deferred: {reason.value}"
        super().__init__(message)
        self.resource = resource
        self.in_use = in_use
        self.limit = limit
        self.reason = reason


def _ttl_seconds(deadline: datetime) -> float:
    remaining = (deadline - datetime.now(UTC)).total_seconds()
    return min(max(remaining, 1.0), MAX_LEASE_TTL_SECONDS)


@dataclass(slots=True)
class Lease:
    """A held lease. Renew it while running; the gate releases it."""

    store: ThreadedLeaseStore
    org_id: OrganizationID
    resource: ConcurrencyResource
    lease_id: str
    units: int
    deadline: datetime

    async def renew(self) -> None:
        """Extend the lease to ``min(deadline, now + MAX_LEASE_TTL_SECONDS)``. Never raises."""
        try:
            held = await self.store.renew(
                self.org_id,
                self.resource,
                self.lease_id,
                units=self.units,
                ttl_seconds=_ttl_seconds(self.deadline),
                timeout_seconds=RENEW_TIMEOUT_SECONDS,
            )
        except Exception as e:
            logger.warning(
                "concurrency.renew_failed",
                org_id=str(self.org_id),
                resource=self.resource.value,
                lease_id=self.lease_id,
                error=str(e),
            )
            return
        if not held:
            logger.warning(
                "concurrency.lease_lost",
                org_id=str(self.org_id),
                resource=self.resource.value,
                lease_id=self.lease_id,
            )

    async def release(self, *, pop_waiters: bool = False) -> list[Waiter]:
        """Release the lease. Never raises; expiry covers a failed release.

        Args:
            pop_waiters: Also pop up to one oldest blocked run per freed unit.
                Only a caller that wakes them should pop.

        Returns:
            The popped runs to wake in FIFO order, or ``[]``.
        """
        try:
            if pop_waiters:
                return await self.store.release_and_pop_waiters(
                    self.org_id,
                    self.resource,
                    self.lease_id,
                    units=self.units,
                    timeout_seconds=RELEASE_TIMEOUT_SECONDS,
                )
            await self.store.release(
                self.org_id,
                self.resource,
                self.lease_id,
                units=self.units,
                timeout_seconds=RELEASE_TIMEOUT_SECONDS,
            )
        except Exception as e:
            logger.warning(
                "concurrency.release_failed",
                org_id=str(self.org_id),
                resource=self.resource.value,
                lease_id=self.lease_id,
                units=self.units,
                error=str(e),
            )
        return []


@dataclass(frozen=True, slots=True)
class _Unlimited:
    """No limit applies; run uncounted without touching the store."""


def _is_local_failure(
    error: Exception,
    store: LeaseStore | None,
    io_loop_lag_seconds: float | None,
) -> bool:
    """Whether a failed Redis step points at this process, not at Redis.

    A timeout while the I/O thread's event loop lags, or an exhausted
    connection pool, means the reply was late or never sent because this
    process is busy. Without a lag reading a timeout counts as an outage.
    """
    if isinstance(error, LeasePoolExhaustedError):
        return True
    if isinstance(error, RedisConnectionError) and store is not None:
        return store.pool_exhausted()
    if isinstance(error, TimeoutError | RedisTimeoutError):
        return (
            io_loop_lag_seconds is not None
            and io_loop_lag_seconds
            >= config.TRACECAT__ADMISSION_OVERLOAD_LOOP_LAG_SECONDS
        )
    return False


async def _try_admit(
    *,
    org_id: OrganizationID,
    resource: ConcurrencyResource,
    lease_id: str,
    units: int,
    limit: int,
    deadline: datetime,
    waiter: Waiter | None,
    dequeue_waiter: bool = False,
) -> tuple[AttemptResult, Lease | None]:
    units = min(units, limit)
    ttl_seconds = _ttl_seconds(deadline)

    async def _attempt(
        get_store: Callable[[], Awaitable[LeaseStore]],
        io_lag: LoopLagSampler,
    ) -> AttemptResult:
        store: LeaseStore | None = None
        try:
            # The slot wait has its own cap in the store, so a burst never eats
            # into the time Redis has to answer.
            async with asyncio.timeout(
                ATTEMPT_TIMEOUT_SECONDS + LEASE_STORE_POOL_WAIT_TIMEOUT_SECONDS
            ):
                store = await get_store()
                admission = await store.try_acquire(
                    org_id,
                    resource,
                    lease_id,
                    units=units,
                    limit=limit,
                    ttl_seconds=ttl_seconds,
                    waiter=waiter,
                    dequeue_waiter=dequeue_waiter,
                )
        except Exception as e:
            io_lag_seconds = io_lag.max_lag_seconds()
            if _is_local_failure(e, store, io_lag_seconds):
                return AttemptResult(
                    admission=Deferred(
                        reason=NotAdmittedReason.EXECUTOR_OVERLOADED, error=e
                    ),
                    io_loop_lag_seconds=io_lag_seconds,
                )
            return AttemptResult(
                admission=Unenforced(error=e),
                io_loop_lag_seconds=io_lag_seconds,
            )
        return AttemptResult(admission=admission)

    try:
        runtime = await ensure_lease_store_runtime()
        result = await runtime.run(_attempt)
    except Exception as e:
        return (
            AttemptResult(
                admission=Unenforced(error=e),
                io_loop_lag_seconds=current_io_loop_lag_seconds(),
            ),
            None,
        )
    if isinstance(result.admission, Admitted):
        return result, Lease(
            store=ThreadedLeaseStore(runtime),
            org_id=org_id,
            resource=resource,
            lease_id=lease_id,
            units=units,
            deadline=deadline,
        )
    return result, None


async def _release_quietly(
    org_id: OrganizationID, resource: ConcurrencyResource, lease_id: str, units: int
) -> None:
    """Best-effort release of a lease whose acquire reply may have been lost.

    It never pops a waiter: nothing here can deliver the wake.
    """
    try:
        store = ThreadedLeaseStore(await ensure_lease_store_runtime())
        await store.release(
            org_id,
            resource,
            lease_id,
            units=max(1, units),
            timeout_seconds=RELEASE_TIMEOUT_SECONDS,
        )
    except Exception:
        # Expiry (at most MAX_LEASE_TTL_SECONDS) covers it.
        pass


def _fail_open(
    *,
    org_id: OrganizationID,
    resource: ConcurrencyResource,
    reason: str,
    error: BaseException | None = None,
    io_loop_lag_seconds: float | None = None,
) -> None:
    record_outcome(resource, AdmissionOutcome.FAIL_OPEN, reason=reason)
    logger.warning(
        "concurrency.fail_open",
        org_id=str(org_id),
        resource=resource.value,
        reason=reason,
        loop_lag_seconds=loop_lag.max_lag_seconds(),
        io_loop_lag_seconds=io_loop_lag_seconds,
        error=str(error) if error is not None else None,
    )


async def acquire(
    *,
    org_id: OrganizationID,
    resource: ConcurrencyResource,
    lease_id: str,
    units: int,
    deadline: datetime,
    waiter: Waiter | None = None,
    dequeue_waiter: bool = False,
) -> Lease | None:
    """Take a lease, or return ``None`` when the work should run uncounted.

    Args:
        waiter: The run to queue for a wake on release if the organization is
            at its limit.
        dequeue_waiter: Remove ``waiter`` from the queue when admitted (active
            probes only).

    Raises:
        NotAdmittedError: The organization is at its limit, or the attempt was
            deferred (executor overloaded or limit unavailable).
    """
    global _breaker_open_until, _consecutive_failures

    if not is_feature_enabled(FeatureFlag.WORKFLOW_CONCURRENCY_LIMITS):
        return None
    if time.monotonic() < _breaker_open_until:
        _fail_open(
            org_id=org_id,
            resource=resource,
            reason="breaker_open",
            io_loop_lag_seconds=current_io_loop_lag_seconds(),
        )
        return None

    give_up_at: float | None = None
    backoff = RETRY_BACKOFF_SECONDS
    # An attempt whose Redis reply was lost may hold the lease; release it on
    # any way out that doesn't keep it.
    lease_uncertain = False
    while True:
        io_loop_lag_seconds: float | None = None
        try:
            limit = await resolve_limit(org_id, resource)
        except LimitUnavailableError as e:
            admission: Admitted | Busy | Unenforced | Deferred | _Unlimited = Deferred(
                reason=NotAdmittedReason.LIMIT_UNAVAILABLE, error=e
            )
            lease: Lease | None = None
        else:
            if limit is None:
                admission, lease = _Unlimited(), None
            elif limit <= 0:
                # Tier APIs don't validate this yet. Never wait forever on a bad value.
                logger.error(
                    "concurrency.invalid_limit",
                    org_id=str(org_id),
                    resource=resource.value,
                    limit=limit,
                )
                admission, lease = _Unlimited(), None
            else:
                # Start the Redis fail-open budget after the limit lookup returns,
                # so a slow cold-pod DB read never consumes Redis retries.
                if give_up_at is None:
                    give_up_at = time.monotonic() + FAIL_OPEN_AFTER_SECONDS
                attempt_result, lease = await _try_admit(
                    org_id=org_id,
                    resource=resource,
                    lease_id=lease_id,
                    units=max(1, units),
                    limit=limit,
                    deadline=deadline,
                    waiter=waiter,
                    dequeue_waiter=dequeue_waiter,
                )
                admission = attempt_result.admission
                io_loop_lag_seconds = attempt_result.io_loop_lag_seconds
        match admission:
            case _Unlimited():
                return None
            case Admitted(in_use=in_use, limit=limit):
                _consecutive_failures = 0
                record_outcome(resource, AdmissionOutcome.ADMITTED)
                logger.debug(
                    "concurrency.admitted",
                    org_id=str(org_id),
                    resource=resource.value,
                    lease_id=lease_id,
                    in_use=in_use,
                    limit=limit,
                )
                return lease
            case Busy(in_use=in_use, limit=limit):
                _consecutive_failures = 0
                record_outcome(resource, AdmissionOutcome.BUSY)
                logger.info(
                    "concurrency.busy",
                    org_id=str(org_id),
                    resource=resource.value,
                    lease_id=lease_id,
                    in_use=in_use,
                    limit=limit,
                    queued=waiter is not None,
                )
                raise NotAdmittedError(resource=resource, in_use=in_use, limit=limit)
            case Deferred(reason=reason, error=error):
                # Only an exhausted pool defers on a connection error, and it
                # never sent the acquire: a release would only add to the pool.
                pool_exhausted = isinstance(error, RedisConnectionError)
                sent = (
                    reason is NotAdmittedReason.EXECUTOR_OVERLOADED
                    and not pool_exhausted
                )
                if lease_uncertain or sent:
                    await _release_quietly(org_id, resource, lease_id, units)
                record_outcome(resource, AdmissionOutcome.DEFERRED, reason=reason.value)
                logger.warning(
                    "concurrency.deferred",
                    org_id=str(org_id),
                    resource=resource.value,
                    lease_id=lease_id,
                    reason=reason.value,
                    loop_lag_seconds=loop_lag.max_lag_seconds(),
                    io_loop_lag_seconds=io_loop_lag_seconds,
                    error=repr(error),
                )
                raise NotAdmittedError(
                    resource=resource,
                    in_use=UNKNOWN_COUNT,
                    limit=UNKNOWN_COUNT,
                    reason=reason,
                )
            case Unenforced(error=error):
                lease_uncertain = True
                if give_up_at is not None and time.monotonic() + backoff >= give_up_at:
                    _consecutive_failures += 1
                    if _consecutive_failures >= BREAKER_FAILURE_THRESHOLD:
                        # Redis is shared by every org: skip it for a while.
                        _breaker_open_until = time.monotonic() + BREAKER_SECONDS
                        _consecutive_failures = 0
                    # The acquire may have run with its reply lost.
                    await _release_quietly(org_id, resource, lease_id, units)
                    _fail_open(
                        org_id=org_id,
                        resource=resource,
                        reason="store_unavailable",
                        error=error,
                        io_loop_lag_seconds=io_loop_lag_seconds,
                    )
                    return None
                await asyncio.sleep(backoff)
                backoff *= 2


def activity_lease_id(info: activity.Info) -> str:
    """Attempt-specific lease ID for an activity: a retry never reuses a lease."""
    run_id = info.workflow_run_id or info.workflow_id or "no-workflow"
    return f"{run_id}:{info.activity_id}:{info.attempt}"


def activity_lease_deadline(info: activity.Info, *, fallback: timedelta) -> datetime:
    """When an activity attempt must end; a lease never outlives it.

    Uses the earlier of the start-to-close and schedule-to-close deadlines when
    both timeouts are set, falling back to ``now + fallback`` when neither is.
    """
    deadlines: list[datetime] = []
    if info.start_to_close_timeout is not None:
        deadlines.append(info.started_time + info.start_to_close_timeout)
    if info.schedule_to_close_timeout is not None:
        deadlines.append(info.scheduled_time + info.schedule_to_close_timeout)
    if deadlines:
        return min(deadlines)
    return datetime.now(UTC) + fallback


def reset_breaker() -> None:
    """Close the fail-open breaker and clear its failure counter (tests)."""
    global _breaker_open_until, _consecutive_failures
    _breaker_open_until = 0.0
    _consecutive_failures = 0
