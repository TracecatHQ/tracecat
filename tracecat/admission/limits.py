"""Resolve per-organization concurrency limits with a short in-process cache.

Concurrent cache misses for one organization share a single database read.
``resolve_limit`` serves a soft-stale cached value (between one and two TTLs)
immediately while starting at most one background refresh per organization;
without a usable cached value (cold process, ``TTL <= 0``, or at/past two
TTLs), callers wait for the shared read up to
``READ_TIMEOUT_SECONDS + LOOKUP_TIMEOUT_SECONDS`` and defer with
``LimitUnavailableError`` if it fails. ``get_effective_limits`` never serves a
stale value.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from time import monotonic
from typing import Any, Final, Literal

from tracecat import config
from tracecat.admission.types import ConcurrencyResource
from tracecat.db.engine import get_async_session_tenant_context_manager
from tracecat.identifiers import OrganizationID
from tracecat.logger import logger
from tracecat.observability.loop_lag import sampler as loop_lag
from tracecat.tiers.schemas import EffectiveLimits
from tracecat.tiers.service import TierService

LOOKUP_TIMEOUT_SECONDS: Final = 1.0
"""Caller lookup timeout for best-effort pre-checks, slow-read logging, and
the margin over ``READ_TIMEOUT_SECONDS`` on blocking reads."""

READ_TIMEOUT_SECONDS: Final = 10.0
"""Ceiling for the shared database read, so a stalled read can't pin an org's
lookups or hold a connection; the next caller then starts a fresh read."""


class LimitUnavailableError(Exception):
    """The limit couldn't be read and no recent enough cached value exists."""


@dataclass(frozen=True, slots=True)
class _CachedLimits:
    limits: EffectiveLimits
    fetched_at: float


_cache: dict[OrganizationID, _CachedLimits] = {}
_in_flight: dict[OrganizationID, asyncio.Task[EffectiveLimits]] = {}
_in_flight_waiters: dict[asyncio.Task[Any], int] = {}
_stale_logged: set[OrganizationID] = set()
"""Orgs already warned about serving a stale limit since their last good read."""


async def _read(org_id: OrganizationID) -> EffectiveLimits:
    # Activities run without a ctx_role; scope the read to the org explicitly.
    started_at = monotonic()
    cold = org_id not in _cache
    session_seconds: float | None = None
    outcome: Literal["ok", "timeout", "cancelled", "error"] = "error"
    try:
        async with (
            asyncio.timeout(READ_TIMEOUT_SECONDS),
            get_async_session_tenant_context_manager(organization_id=org_id) as session,
        ):
            session_seconds = monotonic() - started_at
            limits = await TierService(session).get_effective_limits(org_id)
        outcome = "ok"
    except TimeoutError:
        outcome = "timeout"
        raise
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    finally:
        finished_at = monotonic()
        duration_seconds = finished_at - started_at
        task = asyncio.current_task()
        waiters = _in_flight_waiters.get(task, 1) if task is not None else 1
        log = (
            logger.info
            if cold or outcome != "ok" or duration_seconds > LOOKUP_TIMEOUT_SECONDS
            else logger.debug
        )
        log(
            "concurrency.limits_read",
            org_id=str(org_id),
            cold=cold,
            outcome=outcome,
            duration_seconds=duration_seconds,
            session_seconds=session_seconds,
            loop_lag_seconds=loop_lag.max_lag_seconds(),
            waiters=waiters,
        )
    if config.TRACECAT__TIER_LIMITS_CACHE_TTL_SECONDS > 0:
        _cache[org_id] = _CachedLimits(limits=limits, fetched_at=finished_at)
    _stale_logged.discard(org_id)
    return limits


def _on_read_done(org_id: OrganizationID, task: asyncio.Task[EffectiveLimits]) -> None:
    if _in_flight.get(org_id) is task:
        del _in_flight[org_id]
    waiters = _in_flight_waiters.pop(task, 0)
    if task.cancelled():
        return
    # Mark the error retrieved even if every waiter timed out or ran in the background.
    exc = task.exception()
    if exc is not None and waiters == 0 and org_id not in _stale_logged:
        _stale_logged.add(org_id)
        cached = _cache.get(org_id)
        age_seconds = monotonic() - cached.fetched_at if cached is not None else None
        logger.warning(
            "concurrency.stale_limit",
            org_id=str(org_id),
            age_seconds=age_seconds,
            error=repr(exc),
        )


def _ensure_read(org_id: OrganizationID) -> asyncio.Task[EffectiveLimits]:
    """Return the active read task for ``org_id``, starting one if needed."""
    task = _in_flight.get(org_id)
    if task is None or task.done() or task.get_loop() is not asyncio.get_running_loop():
        task = asyncio.create_task(_read(org_id))
        _in_flight[org_id] = task
        _in_flight_waiters[task] = 0
        task.add_done_callback(lambda t: _on_read_done(org_id, t))
    return task


async def _load(org_id: OrganizationID) -> EffectiveLimits:
    """Read an organization's limits; concurrent callers share one read.

    A caller that times out or is cancelled leaves the read running for the
    others.
    """
    task = _ensure_read(org_id)
    _in_flight_waiters[task] = _in_flight_waiters.get(task, 0) + 1
    return await asyncio.shield(task)


def _cached(
    org_id: OrganizationID, now: float, *, allow_stale: bool = False
) -> _CachedLimits | None:
    ttl_seconds = config.TRACECAT__TIER_LIMITS_CACHE_TTL_SECONDS
    if ttl_seconds <= 0:
        return None
    cached = _cache.get(org_id)
    window_seconds = 2 * ttl_seconds if allow_stale else ttl_seconds
    if cached is not None and now < cached.fetched_at + window_seconds:
        return cached
    return None


async def get_effective_limits(org_id: OrganizationID) -> EffectiveLimits:
    """Return an organization's effective limits, cached per process.

    The cache lives for ``TRACECAT__TIER_LIMITS_CACHE_TTL_SECONDS`` (30 s by
    default), so a changed limit applies within that long; 0 disables it.

    Raises:
        Exception: Any lookup failure. Callers decide how to degrade.
    """
    if (cached := _cached(org_id, monotonic())) is not None:
        return cached.limits
    return await _load(org_id)


def limit_for(limits: EffectiveLimits, resource: ConcurrencyResource) -> int | None:
    """Pick one resource's limit from an organization's effective limits."""
    match resource:
        case ConcurrencyResource.ACTIONS:
            return limits.max_concurrent_actions
        case ConcurrencyResource.TOOL_CALLS:
            return limits.max_concurrent_tool_calls
        case ConcurrencyResource.AGENT_TURNS:
            return limits.max_concurrent_agent_turns


async def resolve_limit(
    org_id: OrganizationID,
    resource: ConcurrencyResource,
    *,
    timeout_seconds: float | None = None,
) -> int | None:
    """Return an organization's limit for one resource; ``None`` means unlimited.

    Fresh cached values (within one TTL) return immediately. Soft-stale cached
    values (between one and two TTLs) also return immediately while starting at
    most one background refresh for the organization. Without a usable cached
    value (cold process, ``TTL <= 0``, or at/past two TTLs), waits for the
    shared in-flight read up to ``timeout_seconds`` (or
    ``READ_TIMEOUT_SECONDS + LOOKUP_TIMEOUT_SECONDS`` when ``None``) so callers
    remain bounded even if a shielded session close stalls after the inner read
    timeout.

    Args:
        org_id: Organization whose effective limit is being resolved.
        resource: Concurrency resource to pick from the effective limits.
        timeout_seconds: Optional explicit caller wait cap in seconds for
            blocking reads (cold, ``TTL <= 0``, or at/past two TTLs). Ignored
            when a fresh or soft-stale cached value is served immediately.
            ``None`` uses ``READ_TIMEOUT_SECONDS + LOOKUP_TIMEOUT_SECONDS``.

    Raises:
        LimitUnavailableError: The lookup failed or timed out, and no usable
            cached limit exists (cold, ``TTL <= 0``, or at/past two TTLs).
    """
    now = monotonic()
    if (cached := _cached(org_id, now)) is not None:
        return limit_for(cached.limits, resource)
    if (stale := _cached(org_id, now, allow_stale=True)) is not None:
        _ensure_read(org_id)
        return limit_for(stale.limits, resource)
    # Margin over READ_TIMEOUT_SECONDS lets the inner timeout clean up
    # first, while still bounding callers if session close hangs.
    wait_seconds = (
        timeout_seconds
        if timeout_seconds is not None
        else READ_TIMEOUT_SECONDS + LOOKUP_TIMEOUT_SECONDS
    )
    try:
        async with asyncio.timeout(wait_seconds):
            limits = await _load(org_id)
    except Exception as e:
        # A concurrent read may have populated a fresh value before our timeout fired.
        if (cached := _cached(org_id, monotonic())) is not None:
            return limit_for(cached.limits, resource)
        raise LimitUnavailableError(
            f"Could not read the {resource.value} limit: {e!r}"
        ) from e
    return limit_for(limits, resource)


def clear_limits_cache() -> None:
    """Drop every cached entry and pending read (tests)."""
    for task in _in_flight.values():
        task.cancel()
    _cache.clear()
    _in_flight.clear()
    _in_flight_waiters.clear()
    _stale_logged.clear()
