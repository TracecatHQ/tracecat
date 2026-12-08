"""Admission gate behaviour with a mocked lease store and limit lookup."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, NumberDataPoint
from redis.exceptions import ConnectionError as RedisConnectionError

from tracecat import config
from tracecat.admission import gate, limits
from tracecat.admission import metrics as admission_metrics
from tracecat.admission.gate import NotAdmittedError
from tracecat.admission.leases import LeaseStore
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
async def test_warm_cache_slow_read_serves_stale_after_lookup_timeout(
    clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When a usable stale value exists, callers still time out at LOOKUP_TIMEOUT_SECONDS."""
    monkeypatch.setattr(limits, "LOOKUP_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(limits, "READ_TIMEOUT_SECONDS", 5.0)
    limits._cache[ORG_ID] = limits._CachedLimits(
        limits=_effective(4), fetched_at=clock.now - 45
    )
    release = asyncio.Event()

    async def slow_refresh(org_id: uuid.UUID) -> EffectiveLimits:
        del org_id
        await release.wait()
        return _effective(2)

    read = AsyncMock(side_effect=slow_refresh)
    with _patch_tier_read(read), patch.object(limits, "logger") as log:
        assert await limits.resolve_limit(ORG_ID, ACTIONS) == 4
        assert log.warning.call_count == 1
        assert log.warning.call_args.args[0] == "concurrency.stale_limit"
        # Returned on LOOKUP_TIMEOUT_SECONDS while the shared refresh kept running.
        in_flight = limits._in_flight[ORG_ID]
        assert not in_flight.done()
        release.set()
        await in_flight
        assert await limits.resolve_limit(ORG_ID, ACTIONS) == 2

    read.assert_awaited_once_with(ORG_ID)


def test_pool_check_never_raises_on_an_unexpected_pool() -> None:
    client = MagicMock()
    client.connection_pool = object()  # No redis-py internals.
    store = LeaseStore(client)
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
