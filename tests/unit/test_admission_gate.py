"""Admission gate behaviour with a mocked lease store and limit lookup."""

from __future__ import annotations

import asyncio
import gc
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import redis.asyncio
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, NumberDataPoint
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from temporalio.testing import ActivityEnvironment

from tracecat import config
from tracecat.admission import gate, limits
from tracecat.admission import metrics as admission_metrics
from tracecat.admission.gate import NotAdmittedError
from tracecat.admission.leases import (
    LEASE_RENEW_INTERVAL_SECONDS,
    MAX_LEASE_TTL_SECONDS,
    LeaseStore,
)
from tracecat.admission.limits import LimitUnavailableError
from tracecat.admission.types import (
    Admitted,
    Busy,
    ConcurrencyResource,
    NotAdmittedReason,
)
from tracecat.feature_flags.enums import FeatureFlag
from tracecat.tiers.schemas import EffectiveLimits

ORG_ID = uuid.UUID("00000000-0000-4000-8000-000000000222")
ACTIONS = ConcurrencyResource.ACTIONS


def _deadline() -> datetime:
    return datetime.now(UTC) + timedelta(minutes=5)


@pytest.fixture(autouse=True)
def flag_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(
        config, "TRACECAT__FEATURE_FLAGS", {FeatureFlag.WORKFLOW_CONCURRENCY_LIMITS}
    )
    # Wide enough that a slow CI runner still fits several attempts.
    monkeypatch.setattr(gate, "FAIL_OPEN_AFTER_SECONDS", 0.5)
    monkeypatch.setattr(gate, "RETRY_BACKOFF_SECONDS", 0.01)
    gate.reset_breaker()
    limits.clear_limits_cache()
    yield
    gate.reset_breaker()
    limits.clear_limits_cache()


def _store(admission: Admitted | Busy) -> MagicMock:
    store = MagicMock()
    store.try_acquire = AsyncMock(return_value=admission)
    store.renew = AsyncMock(return_value=True)
    store.release = AsyncMock(return_value=None)
    store.pool_exhausted = MagicMock(return_value=False)
    return store


class _FakeRuntime:
    """In-loop stand-in for ``LeaseStoreRuntime`` in mocked gate unit tests."""

    def __init__(
        self,
        get_store: AsyncMock,
        *,
        io_lag: float | None = 0.0,
    ) -> None:
        self.get_store = get_store
        self.io_lag_sampler = MagicMock()
        self.io_lag_sampler.max_lag_seconds = MagicMock(return_value=io_lag)

    def current_io_loop_lag_seconds(self) -> float | None:
        return self.io_lag_sampler.max_lag_seconds()

    async def run(self, fn: Any) -> Any:
        return await fn(self.get_store, self.io_lag_sampler)

    async def run_store_op(
        self, op: Any, *, timeout_seconds: float | None = None
    ) -> Any:
        if timeout_seconds is not None:
            async with asyncio.timeout(timeout_seconds):
                store = await self.get_store()
                return await op(store)
        store = await self.get_store()
        return await op(store)


@contextmanager
def _patch_runtime(
    store_or_factory: MagicMock | AsyncMock,
    *,
    io_lag: float | None = 0.0,
) -> Iterator[AsyncMock]:
    get_store = (
        store_or_factory
        if isinstance(store_or_factory, AsyncMock)
        else AsyncMock(return_value=store_or_factory)
    )
    runtime = _FakeRuntime(get_store, io_lag=io_lag)
    with (
        patch.object(
            gate, "ensure_lease_store_runtime", new=AsyncMock(return_value=runtime)
        ),
        patch.object(
            gate,
            "current_io_loop_lag_seconds",
            side_effect=runtime.current_io_loop_lag_seconds,
        ),
    ):
        yield get_store


async def _admit(units: int = 1) -> gate.Lease | None:
    return await gate.acquire(
        org_id=ORG_ID,
        resource=ACTIONS,
        lease_id="run:1:1",
        units=units,
        deadline=_deadline(),
    )


@pytest.mark.anyio
async def test_flag_off_touches_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", set())
    resolve = AsyncMock()
    create = AsyncMock()
    with (
        patch.object(gate, "resolve_limit", new=resolve),
        _patch_runtime(create),
    ):
        assert await _admit() is None
    resolve.assert_not_awaited()
    create.assert_not_awaited()


@pytest.mark.anyio
async def test_unlimited_org_never_reaches_redis() -> None:
    create = AsyncMock()
    with (
        patch.object(gate, "resolve_limit", new=AsyncMock(return_value=None)),
        _patch_runtime(create),
    ):
        assert await _admit() is None
    create.assert_not_awaited()


@pytest.mark.anyio
async def test_units_are_clamped_to_the_limit() -> None:
    store = _store(Admitted(in_use=2, limit=2))
    with (
        patch.object(gate, "resolve_limit", new=AsyncMock(return_value=2)),
        _patch_runtime(store),
    ):
        lease = await _admit(units=8)
    assert lease is not None
    assert lease.units == 2
    assert store.try_acquire.await_args.kwargs["units"] == 2
    assert store.try_acquire.await_args.kwargs["limit"] == 2
    assert 0 < store.try_acquire.await_args.kwargs["ttl_seconds"] <= 45


@pytest.mark.anyio
async def test_busy_raises_with_usage() -> None:
    store = _store(Busy(in_use=3, limit=3))
    with (
        patch.object(gate, "resolve_limit", new=AsyncMock(return_value=3)),
        _patch_runtime(store),
        pytest.raises(NotAdmittedError) as exc_info,
    ):
        await _admit()
    assert exc_info.value.in_use == 3
    assert exc_info.value.limit == 3
    assert exc_info.value.resource is ACTIONS


@pytest.mark.anyio
async def test_redis_down_fails_open_then_breaker_opens_after_three_failures() -> None:
    create = AsyncMock(side_effect=ConnectionError("redis down"))
    log = MagicMock()
    exec_lag = MagicMock()
    exec_lag.max_lag_seconds = MagicMock(return_value=0.012)
    with (
        patch.object(gate, "resolve_limit", new=AsyncMock(return_value=1)),
        _patch_runtime(create, io_lag=0.003),
        patch.object(gate, "loop_lag", new=exec_lag),
        patch.object(gate, "logger", new=log),
    ):
        first = await _admit()
        assert gate._breaker_open_until == 0.0
        second = await _admit()
        assert gate._breaker_open_until == 0.0
        third = await _admit()
        assert gate._breaker_open_until > 0.0
        attempts_before_breaker = create.await_count
        fourth = await _admit()

    assert (first, second, third, fourth) == (None, None, None, None)
    assert attempts_before_breaker >= 6
    # The breaker is open: the fourth call didn't try Redis again.
    assert create.await_count == attempts_before_breaker
    events = [c.args[0] for c in log.warning.call_args_list]
    assert events == ["concurrency.fail_open"] * 4
    reasons = [c.kwargs["reason"] for c in log.warning.call_args_list]
    assert reasons == [
        "store_unavailable",
        "store_unavailable",
        "store_unavailable",
        "breaker_open",
    ]
    for call in log.warning.call_args_list:
        assert call.kwargs["loop_lag_seconds"] == pytest.approx(0.012)
        assert call.kwargs["io_loop_lag_seconds"] == pytest.approx(0.003)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "recovery",
    [
        pytest.param(Admitted(in_use=1, limit=5), id="admitted"),
        pytest.param(Busy(in_use=5, limit=5), id="busy"),
    ],
)
async def test_breaker_failure_counter_resets_on_redis_response(
    recovery: Admitted | Busy,
) -> None:
    failing = AsyncMock(side_effect=ConnectionError("redis down"))
    healthy = _store(recovery)
    with patch.object(gate, "resolve_limit", new=AsyncMock(return_value=5)):
        with _patch_runtime(failing):
            assert await _admit() is None
            assert await _admit() is None
            assert gate._breaker_open_until == 0.0
        with _patch_runtime(healthy):
            if isinstance(recovery, Admitted):
                assert await _admit() is not None
            else:
                with pytest.raises(NotAdmittedError):
                    await _admit()
        # Counter was reset: two more failures still keep the breaker closed.
        with _patch_runtime(failing):
            assert await _admit() is None
            assert await _admit() is None
            assert gate._breaker_open_until == 0.0
            assert await _admit() is None
            assert gate._breaker_open_until > 0.0


@pytest.mark.anyio
async def test_runtime_startup_failure_fails_open_without_propagating() -> None:
    """A failed I/O-thread startup fails open instead of crashing the activity."""
    ensure = AsyncMock(side_effect=RuntimeError("thread failed to start"))
    log = MagicMock()
    with (
        patch.object(gate, "resolve_limit", new=AsyncMock(return_value=5)),
        patch.object(gate, "ensure_lease_store_runtime", new=ensure),
        patch.object(gate, "logger", new=log),
    ):
        assert await _admit() is None
    assert ensure.await_count >= 2
    fail_open_calls = [
        c for c in log.warning.call_args_list if c.args[0] == "concurrency.fail_open"
    ]
    assert len(fail_open_calls) == 1
    assert fail_open_calls[0].kwargs["reason"] == "store_unavailable"


@pytest.mark.anyio
async def test_failed_limit_lookup_defers_without_the_breaker() -> None:
    """A lookup failure never fails open and never stops enforcement for others."""
    store = _store(Admitted(in_use=1, limit=5))
    create = AsyncMock(return_value=store)
    resolve = AsyncMock(side_effect=LimitUnavailableError("db down"))
    with (
        patch.object(gate, "resolve_limit", new=resolve),
        _patch_runtime(create),
        pytest.raises(NotAdmittedError) as exc_info,
    ):
        await _admit()
    assert exc_info.value.reason is NotAdmittedReason.LIMIT_UNAVAILABLE
    assert (exc_info.value.in_use, exc_info.value.limit) == (-1, -1)
    resolve.assert_awaited_once()
    create.assert_not_awaited()
    # The breaker stayed closed: the next call is enforced.
    with (
        patch.object(gate, "resolve_limit", new=AsyncMock(return_value=5)),
        _patch_runtime(create),
    ):
        assert await _admit() is not None


def _pool_full_store(*, exhausted: bool) -> MagicMock:
    store = _store(Admitted(in_use=1, limit=5))
    store.try_acquire = AsyncMock(
        side_effect=RedisConnectionError("Too many connections")
    )
    store.pool_exhausted = MagicMock(return_value=exhausted)
    return store


def _timeout_store(error: Exception) -> MagicMock:
    store = _store(Admitted(in_use=1, limit=5))
    store.try_acquire = AsyncMock(side_effect=error)
    store.pool_exhausted = MagicMock(return_value=False)
    return store


@pytest.mark.parametrize(
    ("store_factory", "lag", "local"),
    [
        pytest.param(
            lambda: _timeout_store(TimeoutError()), 0.5, True, id="timeout-high-lag"
        ),
        pytest.param(
            lambda: _timeout_store(TimeoutError()), 0.01, False, id="timeout-low-lag"
        ),
        pytest.param(
            lambda: _timeout_store(TimeoutError()), None, False, id="timeout-no-sampler"
        ),
        pytest.param(
            lambda: _timeout_store(RedisTimeoutError("socket")),
            0.5,
            True,
            id="redis-timeout-high-lag",
        ),
        pytest.param(
            lambda: _timeout_store(RedisTimeoutError("socket")),
            0.01,
            False,
            id="redis-timeout-low-lag",
        ),
        pytest.param(
            lambda: _timeout_store(RedisConnectionError("refused")),
            0.5,
            False,
            id="error-high-lag",
        ),
        pytest.param(
            lambda: _timeout_store(RedisConnectionError("refused")),
            0.01,
            False,
            id="error-low-lag",
        ),
        pytest.param(
            lambda: _pool_full_store(exhausted=True), 0.01, True, id="pool-exhausted"
        ),
        pytest.param(
            lambda: _pool_full_store(exhausted=False), 0.01, False, id="pool-not-full"
        ),
    ],
)
@pytest.mark.anyio
async def test_classifier_tells_overload_from_outage(
    store_factory: Callable[[], MagicMock], lag: float | None, local: bool
) -> None:
    store = store_factory()
    log = MagicMock()
    with (
        patch.object(gate, "resolve_limit", new=AsyncMock(return_value=5)),
        _patch_runtime(store, io_lag=lag),
        patch.object(gate, "logger", new=log),
    ):
        if local:
            with pytest.raises(NotAdmittedError) as exc_info:
                await _admit(units=2)
            error = exc_info.value
            assert error.reason is NotAdmittedReason.EXECUTOR_OVERLOADED
            assert (error.in_use, error.limit) == (-1, -1)
            # No retry wait: one attempt, then defer.
            assert store.try_acquire.await_count == 1
            # Local overload never moves the shared breaker.
            assert gate._breaker_open_until == 0.0
            assert gate._consecutive_failures == 0
            events = [c.args[0] for c in log.warning.call_args_list]
            assert "concurrency.fail_open" not in events
        else:
            # An outage retries and fails open; 1 failure increments the counter
            # without tripping the breaker until BREAKER_FAILURE_THRESHOLD.
            assert await _admit(units=2) is None
            assert store.try_acquire.await_count >= 2
            assert gate._breaker_open_until == 0.0
            assert gate._consecutive_failures == 1
    if store.pool_exhausted():
        # The acquire never left the pool, so nothing is held: no second call.
        store.release.assert_not_awaited()
    else:
        # A lease whose reply was lost is released by attempt ID.
        store.release.assert_awaited_once_with(ORG_ID, ACTIONS, "run:1:1", units=2)


@pytest.mark.anyio
async def test_overload_deferral_leaves_the_next_call_enforced() -> None:
    with (
        patch.object(gate, "resolve_limit", new=AsyncMock(return_value=5)),
        _patch_runtime(_timeout_store(TimeoutError()), io_lag=1.0),
        pytest.raises(NotAdmittedError),
    ):
        await _admit()
    store = _store(Admitted(in_use=1, limit=5))
    with (
        patch.object(gate, "resolve_limit", new=AsyncMock(return_value=5)),
        _patch_runtime(store),
    ):
        assert await _admit() is not None
    store.try_acquire.assert_awaited_once()


@pytest.mark.anyio
async def test_giving_up_on_redis_releases_a_possibly_taken_lease() -> None:
    """The acquire may have run with its reply lost; release it on the way out."""
    store = _store(Admitted(in_use=1, limit=5))
    store.try_acquire = AsyncMock(side_effect=TimeoutError("reply lost"))
    with (
        patch.object(gate, "resolve_limit", new=AsyncMock(return_value=5)),
        _patch_runtime(store),
    ):
        assert await _admit(units=2) is None
    store.release.assert_awaited_once_with(ORG_ID, ACTIONS, "run:1:1", units=2)


@pytest.mark.anyio
async def test_non_positive_limit_runs_uncounted() -> None:
    create = AsyncMock()
    with (
        patch.object(gate, "resolve_limit", new=AsyncMock(return_value=0)),
        _patch_runtime(create),
    ):
        assert await _admit() is None
    create.assert_not_awaited()


@pytest.mark.anyio
async def test_lease_release_returns_its_units() -> None:
    store = _store(Admitted(in_use=1, limit=5))
    with (
        patch.object(gate, "resolve_limit", new=AsyncMock(return_value=5)),
        _patch_runtime(store),
    ):
        lease = await _admit()
    assert lease is not None

    await lease.release()

    store.release.assert_awaited_once_with(ORG_ID, ACTIONS, "run:1:1", units=1)


@pytest.mark.anyio
async def test_release_and_renew_failures_never_raise() -> None:
    store = _store(Admitted(in_use=1, limit=5))
    store.release = AsyncMock(side_effect=ConnectionError("redis down"))
    store.renew = AsyncMock(side_effect=ConnectionError("redis down"))
    with (
        patch.object(gate, "resolve_limit", new=AsyncMock(return_value=5)),
        _patch_runtime(store),
    ):
        lease = await _admit()
    assert lease is not None

    await lease.renew()
    await lease.release()

    store.renew.assert_awaited_once()
    store.release.assert_awaited_once()


@pytest.mark.anyio
async def test_limits_are_cached_per_process() -> None:
    effective = EffectiveLimits(
        api_rate_limit=None,
        api_burst_capacity=None,
        max_concurrent_workflows=None,
        max_action_executions_per_workflow=None,
        max_concurrent_actions=4,
    )
    service = MagicMock()
    service.get_effective_limits = AsyncMock(return_value=effective)
    session_cm = MagicMock()
    session_cm.__aenter__ = AsyncMock(return_value=MagicMock())
    session_cm.__aexit__ = AsyncMock(return_value=None)
    with (
        patch.object(
            limits,
            "get_async_session_tenant_context_manager",
            return_value=session_cm,
        ) as session_factory,
        patch.object(limits, "TierService", return_value=service),
    ):
        assert await limits.resolve_limit(ORG_ID, ACTIONS) == 4
        assert await limits.resolve_limit(ORG_ID, ACTIONS) == 4
        assert (
            await limits.resolve_limit(ORG_ID, ConcurrencyResource.TOOL_CALLS) is None
        )

    session_factory.assert_called_once_with(organization_id=ORG_ID)
    service.get_effective_limits.assert_awaited_once_with(ORG_ID)


@pytest.mark.anyio
async def test_limits_cache_honours_the_configured_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__TIER_LIMITS_CACHE_TTL_SECONDS", 0)
    effective = EffectiveLimits(
        api_rate_limit=None,
        api_burst_capacity=None,
        max_concurrent_workflows=None,
        max_action_executions_per_workflow=None,
        max_concurrent_actions=4,
    )
    service = MagicMock()
    service.get_effective_limits = AsyncMock(return_value=effective)
    session_cm = MagicMock()
    session_cm.__aenter__ = AsyncMock(return_value=MagicMock())
    session_cm.__aexit__ = AsyncMock(return_value=None)
    with (
        patch.object(
            limits, "get_async_session_tenant_context_manager", return_value=session_cm
        ),
        patch.object(limits, "TierService", return_value=service),
    ):
        await limits.resolve_limit(ORG_ID, ACTIONS)
        await limits.resolve_limit(ORG_ID, ACTIONS)

    # TTL 0 disables the cache: every call reads the tier.
    assert service.get_effective_limits.await_count == 2


def _effective(max_concurrent_actions: int | None) -> EffectiveLimits:
    return EffectiveLimits(
        api_rate_limit=None,
        api_burst_capacity=None,
        max_concurrent_workflows=None,
        max_action_executions_per_workflow=None,
        max_concurrent_actions=max_concurrent_actions,
    )


@dataclass
class FakeClock:
    now: float = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock()
    monkeypatch.setattr(limits, "monotonic", fake)
    monkeypatch.setattr(config, "TRACECAT__TIER_LIMITS_CACHE_TTL_SECONDS", 30)
    return fake


@pytest.mark.anyio
async def test_concurrent_cache_misses_share_one_read(clock: FakeClock) -> None:
    del clock
    release = asyncio.Event()
    reads = 0

    async def read(org_id: uuid.UUID) -> EffectiveLimits:
        nonlocal reads
        del org_id
        reads += 1
        await release.wait()
        return _effective(4)

    with patch.object(limits, "_read", new=read):
        waiters = [
            asyncio.create_task(limits.resolve_limit(ORG_ID, ACTIONS))
            for _ in range(20)
        ]
        await asyncio.sleep(0)
        release.set()
        results = await asyncio.gather(*waiters)
    assert results == [4] * 20
    assert reads == 1


@pytest.mark.anyio
async def test_a_timed_out_caller_leaves_the_shared_read_running(
    clock: FakeClock,
) -> None:
    del clock
    release = asyncio.Event()
    reads = 0

    async def read(org_id: uuid.UUID) -> EffectiveLimits:
        nonlocal reads
        del org_id
        reads += 1
        await release.wait()
        return _effective(4)

    with patch.object(limits, "_read", new=read):
        with pytest.raises(LimitUnavailableError):
            await limits.resolve_limit(ORG_ID, ACTIONS, timeout_seconds=0.01)
        patient = asyncio.create_task(limits.resolve_limit(ORG_ID, ACTIONS))
        await asyncio.sleep(0)
        release.set()
        assert await patient == 4
    assert reads == 1


@pytest.mark.anyio
async def test_stale_limit_is_served_for_one_more_ttl_then_deferred(
    clock: FakeClock,
) -> None:
    effective = _effective(4)
    service = MagicMock()
    service.get_effective_limits = AsyncMock(return_value=effective)
    session_cm = MagicMock()
    session_cm.__aenter__ = AsyncMock(return_value=MagicMock())
    session_cm.__aexit__ = AsyncMock(return_value=None)
    with (
        patch.object(
            limits, "get_async_session_tenant_context_manager", return_value=session_cm
        ),
        patch.object(limits, "TierService", return_value=service),
    ):
        assert await limits.resolve_limit(ORG_ID, ACTIONS) == 4

        service.get_effective_limits.side_effect = RuntimeError("db down")
        clock.now += 45  # Expired, inside the one-TTL grace.
        with patch.object(limits, "logger") as log:
            assert await limits.resolve_limit(ORG_ID, ACTIONS) == 4
            await asyncio.gather(*limits._in_flight.values(), return_exceptions=True)
            assert await limits.resolve_limit(ORG_ID, ACTIONS) == 4
            await asyncio.gather(*limits._in_flight.values(), return_exceptions=True)
        # Warned once per outage, not once per admission.
        assert log.warning.call_count == 1

        clock.now += 20  # 65 s old: past two TTLs.
        with pytest.raises(LimitUnavailableError):
            await limits.resolve_limit(ORG_ID, ACTIONS)

        # A refresh that succeeds again serves the new value.
        service.get_effective_limits.side_effect = None
        service.get_effective_limits.return_value = _effective(2)
        assert await limits.resolve_limit(ORG_ID, ACTIONS) == 2


@pytest.mark.anyio
async def test_lookup_failure_without_a_cached_limit_is_unavailable(
    clock: FakeClock,
) -> None:
    del clock

    async def read(org_id: uuid.UUID) -> EffectiveLimits:
        raise RuntimeError("db down")

    with (
        patch.object(limits, "_read", new=read),
        pytest.raises(LimitUnavailableError),
    ):
        await limits.resolve_limit(ORG_ID, ACTIONS)


@pytest.mark.anyio
async def test_failed_background_refresh_does_not_extend_stale_age(
    clock: FakeClock,
) -> None:
    """A soft-stale refresh that fails must not extend the 2 * TTL expiry."""
    initial_fetched_at = clock.now - 59.9
    limits._cache[ORG_ID] = limits._CachedLimits(
        limits=_effective(10), fetched_at=initial_fetched_at
    )

    async def slow_failure(org_id: uuid.UUID) -> EffectiveLimits:
        del org_id
        clock.now += 1.1  # Now 61 s old: past two TTLs.
        raise RuntimeError("db down")

    with patch.object(limits, "_read", new=slow_failure):
        # At 59.9 s (< 2 * TTL), caller gets the soft-stale value immediately.
        assert await limits.resolve_limit(ORG_ID, ACTIONS) == 10
        await asyncio.gather(*limits._in_flight.values(), return_exceptions=True)
        # The failed refresh did not extend fetched_at; once past 2 * TTL, fail closed.
        assert limits._cache[ORG_ID].fetched_at == initial_fetched_at
        with pytest.raises(LimitUnavailableError):
            await limits.resolve_limit(ORG_ID, ACTIONS)


@pytest.mark.anyio
async def test_a_stalled_shared_read_is_bounded(
    clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hung database read ends on its own, so the next caller reads afresh."""
    del clock
    monkeypatch.setattr(limits, "READ_TIMEOUT_SECONDS", 0.05)
    service = MagicMock()
    hang = asyncio.Event()

    async def hung_read(org_id: uuid.UUID) -> EffectiveLimits:
        del org_id
        await hang.wait()
        return _effective(4)

    service.get_effective_limits = hung_read
    session_cm = MagicMock()
    session_cm.__aenter__ = AsyncMock(return_value=MagicMock())
    session_cm.__aexit__ = AsyncMock(return_value=None)
    with (
        patch.object(
            limits, "get_async_session_tenant_context_manager", return_value=session_cm
        ),
        patch.object(limits, "TierService", return_value=service),
    ):
        with pytest.raises(LimitUnavailableError):
            await limits.resolve_limit(ORG_ID, ACTIONS, timeout_seconds=1.0)
        assert ORG_ID not in limits._in_flight
        # The session was exited, releasing its connection.
        session_cm.__aexit__.assert_awaited_once()

        service.get_effective_limits = AsyncMock(return_value=_effective(4))
        assert await limits.resolve_limit(ORG_ID, ACTIONS) == 4


@contextmanager
def _patch_tier_read(
    get_effective_limits: Any,
    *,
    session_enter: Any = None,
) -> Iterator[tuple[MagicMock, MagicMock, MagicMock]]:
    """Patch ``limits`` DB session and ``TierService.get_effective_limits``."""
    session_cm = MagicMock()
    session_cm.__aenter__ = AsyncMock(
        side_effect=session_enter,
        return_value=MagicMock(),
    )
    session_cm.__aexit__ = AsyncMock(return_value=None)
    service = MagicMock()
    service.get_effective_limits = get_effective_limits
    with (
        patch.object(
            limits,
            "get_async_session_tenant_context_manager",
            return_value=session_cm,
        ) as session_factory,
        patch.object(limits, "TierService", return_value=service),
    ):
        yield session_factory, session_cm, service


@pytest.mark.anyio
async def test_cold_cache_slow_read_admits_concurrent_callers_with_one_db_read() -> (
    None
):
    """On a cold pod, a >1 s first read admits every concurrent caller on one DB read."""

    async def slow_read(org_id: uuid.UUID) -> EffectiveLimits:
        assert org_id == ORG_ID
        await asyncio.sleep(1.2)
        return _effective(4)

    read = AsyncMock(side_effect=slow_read)
    store = _store(Admitted(in_use=1, limit=4))
    with (
        _patch_tier_read(read) as (session_factory, _, _),
        _patch_runtime(store),
    ):
        leases = await asyncio.gather(
            *(
                gate.acquire(
                    org_id=ORG_ID,
                    resource=ACTIONS,
                    lease_id=f"run:{i}:1",
                    units=1,
                    deadline=_deadline(),
                )
                for i in range(8)
            )
        )

    assert all(lease is not None for lease in leases)
    session_factory.assert_called_once_with(organization_id=ORG_ID)
    read.assert_awaited_once_with(ORG_ID)


@pytest.mark.anyio
async def test_cold_cache_failing_read_defers_admission() -> None:
    """A cold-pod database failure still defers instead of failing open."""
    create = AsyncMock()
    with (
        _patch_tier_read(AsyncMock(side_effect=RuntimeError("db down"))),
        _patch_runtime(create),
        pytest.raises(NotAdmittedError) as exc_info,
    ):
        await _admit()

    assert exc_info.value.reason is NotAdmittedReason.LIMIT_UNAVAILABLE
    assert (exc_info.value.in_use, exc_info.value.limit) == (-1, -1)
    create.assert_not_awaited()


@pytest.mark.anyio
async def test_cold_cache_stalled_read_defers_at_read_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hung cold-pod read still defers once it hits READ_TIMEOUT_SECONDS."""
    monkeypatch.setattr(limits, "READ_TIMEOUT_SECONDS", 0.05)
    hang = asyncio.Event()

    async def hung_read(org_id: uuid.UUID) -> EffectiveLimits:
        del org_id
        await hang.wait()
        return _effective(4)

    create = AsyncMock()
    with (
        _patch_tier_read(hung_read) as (_, session_cm, _),
        _patch_runtime(create),
        pytest.raises(NotAdmittedError) as exc_info,
    ):
        await _admit()

    assert exc_info.value.reason is NotAdmittedReason.LIMIT_UNAVAILABLE
    assert ORG_ID not in limits._in_flight
    session_cm.__aexit__.assert_awaited_once()
    create.assert_not_awaited()


@pytest.mark.anyio
async def test_cold_cache_hung_session_exit_defers_within_caller_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A shielded session close that hangs past READ_TIMEOUT_SECONDS still defers."""
    monkeypatch.setattr(limits, "READ_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(limits, "LOOKUP_TIMEOUT_SECONDS", 0.1)
    query_hang = asyncio.Event()
    exit_hang = asyncio.Event()
    close_task: asyncio.Task[bool] | None = None

    async def hung_read(org_id: uuid.UUID) -> EffectiveLimits:
        del org_id
        await query_hang.wait()
        return _effective(4)

    async def shielded_hung_exit(*_args: Any) -> None:
        nonlocal close_task
        close_task = asyncio.create_task(exit_hang.wait())
        await asyncio.shield(close_task)

    create = AsyncMock()
    with (
        _patch_tier_read(hung_read) as (_, session_cm, _),
        _patch_runtime(create),
    ):
        session_cm.__aexit__ = AsyncMock(side_effect=shielded_hung_exit)
        # Caller cap is READ_TIMEOUT_SECONDS + LOOKUP_TIMEOUT_SECONDS (0.2 s);
        # 0.5 s leaves CI scheduling headroom while catching unbounded/inflated waits.
        async with asyncio.timeout(0.5):
            with pytest.raises(NotAdmittedError) as exc_info:
                await _admit()
        in_flight = limits._in_flight.get(ORG_ID)
        exit_hang.set()
        if close_task is not None:
            await close_task
        if in_flight is not None:
            with pytest.raises(TimeoutError):
                await in_flight

    assert exc_info.value.reason is NotAdmittedReason.LIMIT_UNAVAILABLE
    create.assert_not_awaited()


@pytest.mark.anyio
async def test_cancelled_cold_caller_leaves_shared_read_running() -> None:
    """Cancelling one cold caller mid-wait must not cancel the shared DB read."""
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_read(org_id: uuid.UUID) -> EffectiveLimits:
        assert org_id == ORG_ID
        started.set()
        await release.wait()
        return _effective(4)

    read = AsyncMock(side_effect=slow_read)
    with _patch_tier_read(read) as (session_factory, _, _):
        cancelled_caller = asyncio.create_task(limits.resolve_limit(ORG_ID, ACTIONS))
        await started.wait()
        survivor = asyncio.create_task(limits.resolve_limit(ORG_ID, ACTIONS))
        await asyncio.sleep(0)

        cancelled_caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled_caller

        shared_task = limits._in_flight[ORG_ID]
        assert not shared_task.cancelled()
        release.set()
        assert await survivor == 4

    session_factory.assert_called_once_with(organization_id=ORG_ID)
    read.assert_awaited_once_with(ORG_ID)


@pytest.mark.anyio
async def test_soft_stale_returns_immediately_and_deduplicates_background_refresh(
    clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Soft-stale calls return without blocking, start one refresh per org, and keep a strong ref."""
    monkeypatch.setattr(limits, "LOOKUP_TIMEOUT_SECONDS", 5.0)
    monkeypatch.setattr(limits, "READ_TIMEOUT_SECONDS", 5.0)
    other_org = uuid.UUID("00000000-0000-4000-8000-000000000333")
    limits._cache[ORG_ID] = limits._CachedLimits(
        limits=_effective(4), fetched_at=clock.now - 45
    )
    limits._cache[other_org] = limits._CachedLimits(
        limits=_effective(6), fetched_at=clock.now - 45
    )
    release = asyncio.Event()
    started_orgs: list[uuid.UUID] = []

    async def slow_refresh(org_id: uuid.UUID) -> EffectiveLimits:
        started_orgs.append(org_id)
        await release.wait()
        return _effective(2 if org_id == ORG_ID else 3)

    read = AsyncMock(side_effect=slow_refresh)
    with _patch_tier_read(read), patch.object(limits, "logger") as log:
        async with asyncio.timeout(0.2):
            results = await asyncio.gather(
                *(limits.resolve_limit(ORG_ID, ACTIONS) for _ in range(10))
            )
            assert await limits.resolve_limit(other_org, ACTIONS) == 6
        assert results == [4] * 10
        log.warning.assert_not_called()

        # Let the scheduled tasks start, then collect garbage with no local ref.
        await asyncio.sleep(0)
        gc.collect()
        assert started_orgs == [ORG_ID, other_org]
        assert not limits._in_flight[ORG_ID].done()
        assert not limits._in_flight[other_org].done()

        release.set()
        await asyncio.gather(*list(limits._in_flight.values()))
        # Lowered limit is observed on the next call once the refresh lands.
        assert await limits.resolve_limit(ORG_ID, ACTIONS) == 2
        assert await limits.resolve_limit(other_org, ACTIONS) == 3

    assert read.await_count == 2


@pytest.mark.anyio
async def test_soft_stale_background_refresh_failure_logs_without_unhandled_task_error(
    clock: FakeClock,
) -> None:
    """A failing background refresh logs, never raises unhandled, and turns unavailable at 2*TTL."""
    initial_fetched_at = clock.now
    limits._cache[ORG_ID] = limits._CachedLimits(
        limits=_effective(4), fetched_at=initial_fetched_at
    )
    loop = asyncio.get_running_loop()
    previous_handler = loop.get_exception_handler()
    loop_exceptions: list[dict[str, Any]] = []
    loop.set_exception_handler(lambda _loop, ctx: loop_exceptions.append(ctx))

    fail_now = asyncio.Event()

    async def failing_read(org_id: uuid.UUID) -> EffectiveLimits:
        del org_id
        await fail_now.wait()
        raise RuntimeError("db down")

    try:
        with (
            _patch_tier_read(AsyncMock(side_effect=failing_read)),
            patch.object(limits, "logger") as log,
        ):
            clock.now += 45  # Soft-stale: 30 <= 45 < 60.
            async with asyncio.timeout(0.2):
                assert await limits.resolve_limit(ORG_ID, ACTIONS) == 4
            assert ORG_ID in limits._in_flight
            fail_now.set()
            # Let the background task fail and its done callback run without awaiting it.
            while ORG_ID in limits._in_flight:
                await asyncio.sleep(0)
            gc.collect()

            assert loop_exceptions == []
            assert limits._cache[ORG_ID].fetched_at == initial_fetched_at
            log.info.assert_called_once()
            assert log.info.call_args.args[0] == "concurrency.limits_read"
            assert log.info.call_args.kwargs["cold"] is False
            assert log.info.call_args.kwargs["outcome"] == "error"
            assert log.info.call_args.kwargs["waiters"] == 0
            log.warning.assert_called_once()
            assert log.warning.call_args.args[0] == "concurrency.stale_limit"
            assert log.warning.call_args.kwargs["org_id"] == str(ORG_ID)
            assert "db down" in log.warning.call_args.kwargs["error"]

            # Still soft-stale: another failure does not extend age or spam warnings.
            clock.now += 10  # 55 s old.
            assert await limits.resolve_limit(ORG_ID, ACTIONS) == 4
            while ORG_ID in limits._in_flight:
                await asyncio.sleep(0)
            gc.collect()
            assert loop_exceptions == []
            assert log.warning.call_count == 1
            assert limits._cache[ORG_ID].fetched_at == initial_fetched_at

            # At 2 * TTL (60 s), the failed refreshes did not extend age: fail closed.
            clock.now += 5  # 60 s old.
            with pytest.raises(LimitUnavailableError):
                await limits.resolve_limit(ORG_ID, ACTIONS)
    finally:
        loop.set_exception_handler(previous_handler)


@pytest.mark.anyio
async def test_soft_stale_with_timeout_seconds_returns_immediately_while_cold_waits(
    clock: FakeClock,
) -> None:
    """Callers passing timeout_seconds skip waiting when soft-stale, but still cap cold/expired."""
    hang = asyncio.Event()

    async def hung_read(org_id: uuid.UUID) -> EffectiveLimits:
        del org_id
        await hang.wait()
        return _effective(2)

    with _patch_tier_read(AsyncMock(side_effect=hung_read)):
        # Cold call still enforces explicit timeout_seconds.
        with pytest.raises(LimitUnavailableError):
            await limits.resolve_limit(ORG_ID, ACTIONS, timeout_seconds=0.02)
        limits.clear_limits_cache()

        # Soft-stale call returns immediately without spending timeout_seconds.
        limits._cache[ORG_ID] = limits._CachedLimits(
            limits=_effective(4), fetched_at=clock.now - 45
        )
        async with asyncio.timeout(0.2):
            assert await limits.resolve_limit(ORG_ID, ACTIONS, timeout_seconds=5.0) == 4
        assert ORG_ID in limits._in_flight

        # Hard-expired (2 * TTL) still enforces explicit timeout_seconds.
        clock.now += 15  # Now 60 s old.
        with pytest.raises(LimitUnavailableError):
            await limits.resolve_limit(ORG_ID, ACTIONS, timeout_seconds=0.02)

        hang.set()
        await asyncio.gather(*list(limits._in_flight.values()))


@pytest.mark.anyio
async def test_get_effective_limits_never_serves_soft_stale_and_shares_refresh(
    clock: FakeClock,
) -> None:
    """get_effective_limits still blocks on soft-stale and shares an in-flight refresh."""
    limits._cache[ORG_ID] = limits._CachedLimits(
        limits=_effective(4), fetched_at=clock.now - 45
    )
    release = asyncio.Event()

    async def slow_refresh(org_id: uuid.UUID) -> EffectiveLimits:
        del org_id
        await release.wait()
        return _effective(2)

    read = AsyncMock(side_effect=slow_refresh)
    with _patch_tier_read(read) as (_, _, service):
        # Soft-stale resolve_limit starts the shared background refresh.
        async with asyncio.timeout(0.2):
            assert await limits.resolve_limit(ORG_ID, ACTIONS) == 4
        strict_waiter = asyncio.create_task(limits.get_effective_limits(ORG_ID))
        await asyncio.sleep(0)
        assert not strict_waiter.done()
        release.set()
        assert (await strict_waiter).max_concurrent_actions == 2
        read.assert_awaited_once_with(ORG_ID)

        # On a DB failure while soft-stale, get_effective_limits still raises.
        clock.now += 45
        service.get_effective_limits = AsyncMock(side_effect=RuntimeError("db down"))
        with pytest.raises(RuntimeError, match="db down"):
            await limits.get_effective_limits(ORG_ID)


@pytest.mark.anyio
@pytest.mark.parametrize("ttl", [0, -1])
async def test_non_positive_ttl_never_serves_stale(
    clock: FakeClock, monkeypatch: pytest.MonkeyPatch, ttl: int
) -> None:
    """TTL <= 0 disables both fresh and soft-stale caching."""
    monkeypatch.setattr(config, "TRACECAT__TIER_LIMITS_CACHE_TTL_SECONDS", ttl)
    limits._cache[ORG_ID] = limits._CachedLimits(
        limits=_effective(4), fetched_at=clock.now
    )
    with (
        _patch_tier_read(AsyncMock(side_effect=RuntimeError("db down"))),
        pytest.raises(LimitUnavailableError),
    ):
        await limits.resolve_limit(ORG_ID, ACTIONS)


@pytest.mark.anyio
@pytest.mark.parametrize("age_seconds", [60.0, 65.0], ids=["at-two-ttls", "past-stale"])
async def test_cache_without_usable_fallback_waits_for_fresh_read(
    clock: FakeClock, age_seconds: float
) -> None:
    """At or past two TTLs, callers have no usable fallback and wait for DB."""
    limits._cache[ORG_ID] = limits._CachedLimits(
        limits=_effective(4), fetched_at=clock.now - age_seconds
    )

    async def slow_refresh(org_id: uuid.UUID) -> EffectiveLimits:
        del org_id
        await asyncio.sleep(1.15)
        return _effective(2)

    with _patch_tier_read(AsyncMock(side_effect=slow_refresh)) as (_, _, service):
        assert await limits.resolve_limit(ORG_ID, ACTIONS) == 2

        # Once past two TTLs, a read failure still defers and never serves stale.
        clock.now += 65
        service.get_effective_limits = AsyncMock(side_effect=RuntimeError("db down"))
        with pytest.raises(LimitUnavailableError):
            await limits.resolve_limit(ORG_ID, ACTIONS)


@pytest.mark.anyio
async def test_slow_cold_limit_read_preserves_redis_retry_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cold DB read longer than FAIL_OPEN_AFTER_SECONDS must not eat Redis retries."""
    monkeypatch.setattr(gate, "FAIL_OPEN_AFTER_SECONDS", 0.2)
    monkeypatch.setattr(gate, "RETRY_BACKOFF_SECONDS", 0.01)

    async def slow_read(org_id: uuid.UUID) -> EffectiveLimits:
        del org_id
        await asyncio.sleep(0.25)
        return _effective(5)

    store = _store(Admitted(in_use=1, limit=5))
    store.try_acquire = AsyncMock(
        side_effect=[RedisConnectionError("transient"), Admitted(in_use=1, limit=5)]
    )
    store.pool_exhausted = MagicMock(return_value=False)

    with (
        _patch_tier_read(AsyncMock(side_effect=slow_read)),
        _patch_runtime(store),
    ):
        lease = await _admit()

    assert lease is not None
    assert store.try_acquire.await_count == 2
    assert gate._breaker_open_until == 0.0


@pytest.mark.anyio
async def test_limits_read_logs_duration_once_per_database_read(
    clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Logs once per DB read: INFO when cold, slow (>1 s), or non-ok; DEBUG otherwise."""
    release = asyncio.Event()
    enter_delay = 0.4
    read_delay = 2.1

    async def slow_enter() -> MagicMock:
        clock.now += enter_delay
        return MagicMock()

    async def slow_read(org_id: uuid.UUID) -> EffectiveLimits:
        del org_id
        await release.wait()
        clock.now += read_delay
        return _effective(4)

    lag_sampler = MagicMock()
    lag_sampler.max_lag_seconds = MagicMock(return_value=0.025)

    with (
        _patch_tier_read(
            AsyncMock(side_effect=slow_read), session_enter=slow_enter
        ) as (_, session_cm, service),
        patch.object(limits, "logger") as log,
        patch.object(limits, "loop_lag", new=lag_sampler),
    ):
        waiters = [
            asyncio.create_task(limits.resolve_limit(ORG_ID, ACTIONS)) for _ in range(5)
        ]
        await asyncio.sleep(0)
        release.set()
        assert await asyncio.gather(*waiters) == [4] * 5

        log.info.assert_called_once()
        log.debug.assert_not_called()
        assert log.info.call_args.args[0] == "concurrency.limits_read"
        fields = log.info.call_args.kwargs
        assert fields["org_id"] == str(ORG_ID)
        assert fields["cold"] is True
        assert fields["outcome"] == "ok"
        assert fields["session_seconds"] == pytest.approx(0.4)
        assert fields["duration_seconds"] == pytest.approx(2.5)
        assert fields["loop_lag_seconds"] == pytest.approx(0.025)
        assert fields["waiters"] == 5

        # Fast warm ok refresh logs at DEBUG, not INFO.
        clock.now += 35
        enter_delay = 0.05
        read_delay = 0.15
        assert await limits.resolve_limit(ORG_ID, ACTIONS) == 4
        await limits._in_flight[ORG_ID]
        assert log.info.call_count == 1
        log.debug.assert_called_once()
        debug_fields = log.debug.call_args.kwargs
        assert debug_fields["cold"] is False
        assert debug_fields["outcome"] == "ok"
        assert debug_fields["duration_seconds"] == pytest.approx(0.2)
        assert debug_fields["waiters"] == 0

        # Slow warm ok refresh (>1 s) logs at INFO.
        clock.now += 35
        enter_delay = 0.2
        read_delay = 1.3
        assert await limits.resolve_limit(ORG_ID, ACTIONS) == 4
        await limits._in_flight[ORG_ID]
        assert log.info.call_count == 2
        slow_warm_fields = log.info.call_args.kwargs
        assert slow_warm_fields["cold"] is False
        assert slow_warm_fields["outcome"] == "ok"
        assert slow_warm_fields["duration_seconds"] == pytest.approx(1.5)
        assert slow_warm_fields["waiters"] == 0

        # Warm failing read logs at INFO with cold=False and outcome="error".
        clock.now += 35
        enter_delay = 0.4
        service.get_effective_limits = AsyncMock(side_effect=RuntimeError("db down"))
        assert await limits.resolve_limit(ORG_ID, ACTIONS) == 4
        await asyncio.gather(*limits._in_flight.values(), return_exceptions=True)
        assert log.info.call_count == 3
        fail_fields = log.info.call_args.kwargs
        assert fail_fields["cold"] is False
        assert fail_fields["outcome"] == "error"
        assert fail_fields["session_seconds"] == pytest.approx(0.4)
        assert fail_fields["duration_seconds"] == pytest.approx(0.4)
        assert fail_fields["waiters"] == 0

        # Session checkout timeout logs at INFO with outcome="timeout" and session_seconds=None.
        monkeypatch.setattr(limits, "READ_TIMEOUT_SECONDS", 0.05)
        limits.clear_limits_cache()

        async def hung_enter() -> MagicMock:
            await asyncio.Event().wait()
            return MagicMock()

        session_cm.__aenter__ = AsyncMock(side_effect=hung_enter)
        with pytest.raises(LimitUnavailableError):
            await limits.resolve_limit(ORG_ID, ACTIONS)
        assert log.info.call_count == 4
        timeout_fields = log.info.call_args.kwargs
        assert timeout_fields["cold"] is True
        assert timeout_fields["outcome"] == "timeout"
        assert timeout_fields["session_seconds"] is None
        assert timeout_fields["waiters"] == 1


def test_pool_check_never_raises_on_an_unexpected_pool() -> None:
    client = MagicMock()
    client.connection_pool = object()  # No redis-py internals.
    store = LeaseStore(client)
    assert store.pool_exhausted() is False


@pytest.mark.anyio
async def test_lookup_deferral_after_a_lost_reply_releases_the_lease() -> None:
    """An outage-path retry that then defers on the lookup must not strand a lease."""
    store = _timeout_store(TimeoutError("reply lost"))
    resolve = AsyncMock(side_effect=[5, LimitUnavailableError("db down")])
    with (
        patch.object(gate, "resolve_limit", new=resolve),
        _patch_runtime(store),
        pytest.raises(NotAdmittedError) as exc_info,
    ):
        await _admit(units=2)
    assert exc_info.value.reason is NotAdmittedReason.LIMIT_UNAVAILABLE
    store.release.assert_awaited_once_with(ORG_ID, ACTIONS, "run:1:1", units=2)
    assert gate._breaker_open_until == 0.0


@pytest.mark.anyio
async def test_first_attempt_lookup_deferral_never_touches_redis() -> None:
    create = AsyncMock()
    with (
        patch.object(
            gate,
            "resolve_limit",
            new=AsyncMock(side_effect=LimitUnavailableError("db down")),
        ),
        _patch_runtime(create),
        pytest.raises(NotAdmittedError),
    ):
        await _admit()
    create.assert_not_awaited()


def test_pool_exhausted_reads_a_real_redis_pool() -> None:
    """Checked out without connecting, so no server is needed."""
    client = redis.asyncio.Redis(max_connections=1)
    store = LeaseStore(client)
    assert store.pool_exhausted() is False
    connection = client.connection_pool.get_available_connection()
    assert store.pool_exhausted() is True
    client.connection_pool._in_use_connections.discard(connection)
    assert store.pool_exhausted() is False


@pytest.mark.anyio
async def test_clearing_the_cache_cancels_pending_reads(clock: FakeClock) -> None:
    del clock
    started = asyncio.Event()

    async def hung_read(org_id: uuid.UUID) -> EffectiveLimits:
        del org_id
        started.set()
        await asyncio.Event().wait()
        return _effective(4)

    with patch.object(limits, "_read", new=hung_read):
        waiter = asyncio.create_task(limits.resolve_limit(ORG_ID, ACTIONS))
        await started.wait()
        (read,) = limits._in_flight.values()
        limits.clear_limits_cache()
        # The shielded waiter sees its shared read cancelled.
        with pytest.raises(asyncio.CancelledError):
            await waiter
    assert read.cancelled()
    assert ORG_ID not in limits._cache


@pytest.mark.anyio
async def test_pool_exhausted_deferral_makes_no_second_redis_call() -> None:
    store = _pool_full_store(exhausted=True)
    create = AsyncMock(return_value=store)
    with (
        patch.object(gate, "resolve_limit", new=AsyncMock(return_value=5)),
        _patch_runtime(create),
        pytest.raises(NotAdmittedError) as exc_info,
    ):
        await _admit()
    assert exc_info.value.reason is NotAdmittedReason.EXECUTOR_OVERLOADED
    store.try_acquire.assert_awaited_once()
    create.assert_awaited_once()
    store.release.assert_not_awaited()


@pytest.mark.anyio
async def test_pool_exhausted_after_a_lost_reply_still_releases() -> None:
    """An earlier attempt may hold the lease, so the deferral still releases it."""
    store = _store(Admitted(in_use=1, limit=5))
    store.try_acquire = AsyncMock(
        side_effect=[TimeoutError("reply lost"), RedisConnectionError("full")]
    )
    store.pool_exhausted = MagicMock(return_value=True)
    # A responsive I/O loop makes the timeout an outage, so the gate retries.
    with (
        patch.object(gate, "resolve_limit", new=AsyncMock(return_value=5)),
        _patch_runtime(store, io_lag=0.0),
        pytest.raises(NotAdmittedError) as exc_info,
    ):
        await _admit(units=2)
    assert exc_info.value.reason is NotAdmittedReason.EXECUTOR_OVERLOADED
    assert store.try_acquire.await_count == 2
    store.release.assert_awaited_once_with(ORG_ID, ACTIONS, "run:1:1", units=2)


@pytest.fixture
def reader(monkeypatch: pytest.MonkeyPatch) -> InMemoryMetricReader:
    reader = InMemoryMetricReader()
    meter = MeterProvider(metric_readers=[reader]).get_meter("test")
    monkeypatch.setattr(
        admission_metrics, "_instruments", admission_metrics._Instruments.create(meter)
    )
    return reader


def _outcome_counts(reader: InMemoryMetricReader) -> dict[tuple[str, ...], int]:
    data = reader.get_metrics_data()
    assert data is not None
    counts: dict[tuple[str, ...], int] = {}
    for resource_metrics in data.resource_metrics:
        for scope in resource_metrics.scope_metrics:
            for metric in scope.metrics:
                if metric.name != "admission.outcomes":
                    continue
                for point in metric.data.data_points:
                    assert isinstance(point, NumberDataPoint)
                    attributes = dict(point.attributes or {})
                    key = tuple(
                        str(attributes[name])
                        for name in ("resource", "outcome", "reason")
                        if name in attributes
                    )
                    counts[key] = int(point.value)
    return counts


@pytest.mark.anyio
async def test_gate_outcomes_are_counted_by_resource_and_reason(
    reader: InMemoryMetricReader,
) -> None:
    with patch.object(gate, "resolve_limit", new=AsyncMock(return_value=5)):
        with _patch_runtime(_store(Admitted(in_use=1, limit=5))):
            await _admit()
        with (
            _patch_runtime(_store(Busy(in_use=5, limit=5))),
            pytest.raises(NotAdmittedError),
        ):
            await _admit()
        with (
            _patch_runtime(_timeout_store(TimeoutError()), io_lag=1.0),
            pytest.raises(NotAdmittedError),
        ):
            await _admit()
        with _patch_runtime(AsyncMock(side_effect=ConnectionError("redis down"))):
            for _ in range(gate.BREAKER_FAILURE_THRESHOLD):
                await _admit()
            await _admit()

    assert _outcome_counts(reader) == {
        ("actions", "admitted"): 1,
        ("actions", "busy"): 1,
        ("actions", "deferred", "executor_overloaded"): 1,
        ("actions", "fail_open", "store_unavailable"): gate.BREAKER_FAILURE_THRESHOLD,
        ("actions", "fail_open", "breaker_open"): 1,
    }


SCHEDULED = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    (
        "started_offset",
        "start_to_close",
        "schedule_to_close",
        "expected_offset",
    ),
    [
        pytest.param(
            timedelta(seconds=40),
            timedelta(seconds=120),
            timedelta(seconds=90),
            timedelta(seconds=90),
            id="both-set-schedule-to-close-earlier",
        ),
        pytest.param(
            timedelta(seconds=10),
            timedelta(seconds=30),
            timedelta(seconds=90),
            timedelta(seconds=40),
            id="both-set-start-to-close-earlier",
        ),
        pytest.param(
            timedelta(seconds=30),
            timedelta(seconds=60),
            timedelta(seconds=90),
            timedelta(seconds=90),
            id="both-set-equal",
        ),
        pytest.param(
            timedelta(seconds=20),
            timedelta(seconds=120),
            None,
            timedelta(seconds=140),
            id="only-start-to-close",
        ),
        pytest.param(
            timedelta(seconds=20),
            None,
            timedelta(seconds=90),
            timedelta(seconds=90),
            id="only-schedule-to-close",
        ),
        pytest.param(
            timedelta(seconds=10),
            timedelta(0),
            timedelta(seconds=90),
            timedelta(seconds=10),
            id="zero-start-to-close-is-not-skipped",
        ),
    ],
)
def test_activity_lease_deadline_picks_earlier_timeout(
    started_offset: timedelta,
    start_to_close: timedelta | None,
    schedule_to_close: timedelta | None,
    expected_offset: timedelta,
) -> None:
    info = replace(
        ActivityEnvironment.default_info(),
        scheduled_time=SCHEDULED,
        started_time=SCHEDULED + started_offset,
        start_to_close_timeout=start_to_close,
        schedule_to_close_timeout=schedule_to_close,
    )

    deadline = gate.activity_lease_deadline(info, fallback=timedelta(minutes=10))

    assert deadline == SCHEDULED + expected_offset


def test_activity_lease_deadline_falls_back_when_neither_timeout_is_set() -> None:
    info = replace(
        ActivityEnvironment.default_info(),
        scheduled_time=SCHEDULED,
        started_time=SCHEDULED,
        start_to_close_timeout=None,
        schedule_to_close_timeout=None,
    )
    fallback = timedelta(seconds=45)

    before = datetime.now(UTC)
    deadline = gate.activity_lease_deadline(info, fallback=fallback)
    after = datetime.now(UTC)

    assert before + fallback <= deadline <= after + fallback


def test_a_lease_survives_two_missed_renewals() -> None:
    """The gap between renewals leaves room for two slow or failed ones."""
    assert (
        2 * (LEASE_RENEW_INTERVAL_SECONDS + gate.RENEW_TIMEOUT_SECONDS)
        < MAX_LEASE_TTL_SECONDS
    )
