"""Dedicated background I/O thread, cached LeaseStore, and regression tests."""

from __future__ import annotations

import asyncio
import threading
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import redis.asyncio as redis

from tracecat import config
from tracecat.admission import gate, io_thread, leases, limits
from tracecat.admission.io_thread import IO_THREAD_NAME, BackgroundLoopThread
from tracecat.admission.leases import (
    LeaseStore,
    ensure_lease_store_runtime,
    get_lease_store_runtime,
    shutdown_lease_store,
)
from tracecat.admission.types import Admitted, ConcurrencyResource, NotAdmittedReason
from tracecat.feature_flags.enums import FeatureFlag

ORG_ID = uuid.UUID("00000000-0000-4000-8000-000000002798")
ACTIONS = ConcurrencyResource.ACTIONS


def _deadline() -> datetime:
    return datetime.now(UTC) + timedelta(minutes=5)


def _io_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == IO_THREAD_NAME]


@pytest.fixture(autouse=True)
async def clean_gate_and_io_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[None]:
    monkeypatch.setattr(
        config, "TRACECAT__FEATURE_FLAGS", {FeatureFlag.WORKFLOW_CONCURRENCY_LIMITS}
    )
    gate.reset_breaker()
    limits.clear_limits_cache()
    await shutdown_lease_store()
    yield
    await shutdown_lease_store()
    gate.reset_breaker()
    limits.clear_limits_cache()
    assert _io_threads() == []


@pytest.mark.anyio
async def test_cached_lease_store_reused_and_thread_safe_init(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent callers across threads/tasks share one I/O thread and one LeaseStore."""
    created_clients: list[MagicMock] = []
    client_loop_threads: list[str] = []

    def fake_create_redis_client(url: str, **kwargs: Any) -> MagicMock:
        del url, kwargs
        client_loop_threads.append(threading.current_thread().name)
        client = MagicMock(spec=redis.Redis)
        client.register_script = MagicMock(return_value=AsyncMock(return_value=[1, 1]))
        client.aclose = AsyncMock()
        client.connection_pool = MagicMock()
        client.connection_pool.disconnect = AsyncMock()
        client.connection_pool.connection_kwargs = {}
        created_clients.append(client)
        return client

    monkeypatch.setattr(leases, "create_redis_client", fake_create_redis_client)

    # Concurrent threads racing to get the singleton runtime start only one thread.
    barrier = threading.Barrier(4)
    runtimes: list[leases.LeaseStoreRuntime] = []

    def grab_runtime() -> None:
        barrier.wait()
        runtimes.append(get_lease_store_runtime())

    workers = [threading.Thread(target=grab_runtime) for _ in range(4)]
    for t in workers:
        t.start()
    for t in workers:
        t.join(timeout=5.0)

    assert len({id(r) for r in runtimes}) == 1
    assert len(_io_threads()) == 1

    # Concurrent coroutines racing to acquire reuse the same single cached LeaseStore.
    with patch.object(gate, "resolve_limit", new=AsyncMock(return_value=10)):
        acquired = await asyncio.gather(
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

    assert all(lease is not None for lease in acquired)
    assert len(created_clients) == 1
    assert client_loop_threads == [IO_THREAD_NAME]


@pytest.mark.anyio
async def test_main_loop_block_over_attempt_timeout_still_admits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EU incident regression: blocking the main loop > 1 s must not fail-open.

    While ``gate.acquire`` is in flight, another task synchronously blocks the
    main event loop past both ``ATTEMPT_TIMEOUT_SECONDS`` (1.0 s) and
    ``FAIL_OPEN_AFTER_SECONDS`` (2.0 s). Because the lease Redis I/O and its
    timeout run on the dedicated I/O thread, the acquire completes on the first
    attempt with no fail-open and no breaker trip.
    """
    entered = threading.Event()
    io_thread_names: list[str] = []

    async def fast_redis_acquire(
        self: LeaseStore,
        org_id: uuid.UUID,
        resource: ConcurrencyResource,
        lease_id: str,
        *,
        units: int,
        limit: int,
        ttl_seconds: float,
        waiter: Any = None,
        dequeue_waiter: bool = False,
    ) -> Admitted:
        del self, org_id, resource, lease_id, units, ttl_seconds, waiter, dequeue_waiter
        io_thread_names.append(threading.current_thread().name)
        entered.set()
        await asyncio.sleep(0.05)
        return Admitted(in_use=1, limit=limit)

    monkeypatch.setattr(LeaseStore, "try_acquire", fast_redis_acquire)
    log = MagicMock()

    async def block_main_loop() -> None:
        while not entered.is_set():
            await asyncio.sleep(0.001)
        # Synchronously freeze the main loop past ATTEMPT_TIMEOUT_SECONDS (1.0 s)
        # and FAIL_OPEN_AFTER_SECONDS (2.0 s).
        time.sleep(gate.FAIL_OPEN_AFTER_SECONDS + 0.1)

    with (
        patch.object(gate, "resolve_limit", new=AsyncMock(return_value=5)),
        patch.object(gate, "logger", new=log),
    ):
        acquire_task = asyncio.create_task(
            gate.acquire(
                org_id=ORG_ID,
                resource=ACTIONS,
                lease_id="eu-regression:1:1",
                units=1,
                deadline=_deadline(),
            )
        )
        blocker_task = asyncio.create_task(block_main_loop())
        lease, _ = await asyncio.gather(acquire_task, blocker_task)

    assert lease is not None
    assert gate._breaker_open_until == 0.0
    assert io_thread_names == [IO_THREAD_NAME]
    warned_events = [c.args[0] for c in log.warning.call_args_list]
    assert "concurrency.fail_open" not in warned_events
    assert "concurrency.deferred" not in warned_events


@pytest.mark.anyio
async def test_io_thread_lag_defers_as_overload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the I/O thread's own loop lags on a timeout, the gate defers."""
    monkeypatch.setattr(gate, "ATTEMPT_TIMEOUT_SECONDS", 0.05)

    async def timed_out(self: LeaseStore, *args: Any, **kwargs: Any) -> Any:
        del self, args, kwargs
        raise TimeoutError("io loop stalled")

    monkeypatch.setattr(LeaseStore, "try_acquire", timed_out)
    monkeypatch.setattr(LeaseStore, "release", AsyncMock())

    runtime = get_lease_store_runtime()
    monkeypatch.setattr(
        runtime.loop_lag, "max_lag_seconds", MagicMock(return_value=0.5)
    )

    with (
        patch.object(gate, "resolve_limit", new=AsyncMock(return_value=5)),
        pytest.raises(gate.NotAdmittedError) as exc_info,
    ):
        await gate.acquire(
            org_id=ORG_ID,
            resource=ACTIONS,
            lease_id="io-lag:1:1",
            units=1,
            deadline=_deadline(),
        )

    assert exc_info.value.reason is NotAdmittedReason.EXECUTOR_OVERLOADED
    assert gate._breaker_open_until == 0.0


@pytest.mark.anyio
async def test_shutdown_closes_redis_pool_and_joins_io_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """shutdown_lease_store closes the Redis client/pool and leaves no leaked thread."""
    fake_client = MagicMock(spec=redis.Redis)
    fake_client.register_script = MagicMock(return_value=AsyncMock(return_value=[1, 1]))
    fake_client.aclose = AsyncMock()
    fake_client.connection_pool = MagicMock()
    fake_client.connection_pool.disconnect = AsyncMock()
    fake_client.connection_pool.connection_kwargs = {}

    close_calls: list[str] = []
    real_close = leases.close_redis_client

    async def spy_close(client: redis.Redis) -> None:
        close_calls.append(threading.current_thread().name)
        await real_close(client)

    monkeypatch.setattr(
        leases, "create_redis_client", MagicMock(return_value=fake_client)
    )
    monkeypatch.setattr(leases, "close_redis_client", spy_close)

    with patch.object(gate, "resolve_limit", new=AsyncMock(return_value=5)):
        lease = await gate.acquire(
            org_id=ORG_ID,
            resource=ACTIONS,
            lease_id="shutdown:1:1",
            units=1,
            deadline=_deadline(),
        )
    assert lease is not None
    assert len(_io_threads()) == 1

    await shutdown_lease_store()

    assert _io_threads() == []
    assert close_calls == [IO_THREAD_NAME]
    fake_client.aclose.assert_awaited_once()
    fake_client.connection_pool.disconnect.assert_awaited_once()

    # Shutdown is idempotent and a subsequent acquire starts a fresh thread cleanly.
    await shutdown_lease_store()
    with patch.object(gate, "resolve_limit", new=AsyncMock(return_value=5)):
        second = await gate.acquire(
            org_id=ORG_ID,
            resource=ACTIONS,
            lease_id="shutdown:2:1",
            units=1,
            deadline=_deadline(),
        )
    assert second is not None
    assert len(_io_threads()) == 1


@pytest.mark.anyio
async def test_ensure_lease_store_runtime_does_not_block_caller_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cold runtime startup runs off the caller's event loop so sibling tasks tick."""
    real_get = leases.get_lease_store_runtime
    ticks = 0

    def slow_get_runtime() -> leases.LeaseStoreRuntime:
        time.sleep(0.1)
        return real_get()

    monkeypatch.setattr(leases, "get_lease_store_runtime", slow_get_runtime)

    async def ticker(done: asyncio.Event) -> None:
        nonlocal ticks
        while not done.is_set():
            ticks += 1
            await asyncio.sleep(0.01)

    done = asyncio.Event()
    tick_task = asyncio.create_task(ticker(done))
    try:
        runtime = await ensure_lease_store_runtime()
    finally:
        done.set()
        await tick_task

    assert runtime.is_alive()
    assert ticks >= 2


def test_startup_timeout_stops_thread_without_leaking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If startup times out, the background thread is stopped and never leaked."""
    monkeypatch.setattr(io_thread, "STARTUP_TIMEOUT_SECONDS", 0.02)
    release_loop = threading.Event()
    real_new_loop = asyncio.new_event_loop

    def delayed_new_loop() -> asyncio.AbstractEventLoop:
        release_loop.wait(timeout=2.0)
        return real_new_loop()

    monkeypatch.setattr(io_thread.asyncio, "new_event_loop", delayed_new_loop)
    bg = BackgroundLoopThread(name="test-startup-timeout-io")
    try:
        with pytest.raises(RuntimeError, match="did not start in time"):
            bg.start()
    finally:
        release_loop.set()
        bg._thread.join(timeout=2.0)

    assert not bg.is_alive()
    assert bg.closed
    assert [
        t for t in threading.enumerate() if t.name == "test-startup-timeout-io"
    ] == []
