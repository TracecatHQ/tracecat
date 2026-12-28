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

from tracecat import config, loop_thread
from tracecat.admission import gate, leases, limits
from tracecat.admission.leases import (
    IO_THREAD_NAME,
    LEASE_STORE_MAX_CONNECTIONS,
    LEASE_STORE_SOCKET_CONNECT_TIMEOUT_SECONDS,
    LEASE_STORE_SOCKET_TIMEOUT_SECONDS,
    LeasePoolExhaustedError,
    LeaseStore,
    ensure_lease_store_runtime,
    get_lease_store_runtime,
    shutdown_lease_store,
)
from tracecat.admission.types import Admitted, ConcurrencyResource, NotAdmittedReason
from tracecat.feature_flags.enums import FeatureFlag
from tracecat.loop_thread import BackgroundLoopThread
from tracecat.redis.types import RedisAwsIamAuth, RedisPasswordAuth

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


def test_create_lease_redis_client_uses_dedicated_small_pool_via_create_redis_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The I/O-thread client uses create_redis_client with the exact pool params."""
    fake_client = MagicMock(spec=redis.Redis)
    create_mock = MagicMock(return_value=fake_client)
    monkeypatch.setattr(leases, "create_redis_client", create_mock)

    result = leases.create_lease_redis_client("redis://localhost:6379/0")

    assert result is fake_client
    create_mock.assert_called_once_with(
        "redis://localhost:6379/0",
        encoding="utf-8",
        decode_responses=True,
        max_connections=LEASE_STORE_MAX_CONNECTIONS,
        lib_name=None,
        lib_version=None,
        health_check_interval=0,
        socket_keepalive=True,
        socket_connect_timeout=LEASE_STORE_SOCKET_CONNECT_TIMEOUT_SECONDS,
        socket_timeout=LEASE_STORE_SOCKET_TIMEOUT_SECONDS,
    )


@pytest.mark.parametrize(
    ("url", "auth"),
    [
        pytest.param("redis://localhost:6379/0", RedisPasswordAuth(), id="password"),
        pytest.param(
            "rediss://my-group.abc.ng.0001.use1.cache.amazonaws.com:6379/0",
            RedisAwsIamAuth(
                user_id="tracecat",
                replication_group_id="my-group",
                region="us-east-1",
            ),
            id="aws-iam",
        ),
    ],
)
def test_create_lease_redis_client_applies_pool_params_for_password_and_iam(
    monkeypatch: pytest.MonkeyPatch,
    url: str,
    auth: RedisPasswordAuth | RedisAwsIamAuth,
) -> None:
    monkeypatch.setattr(config, "REDIS_AUTH", auth)

    client = leases.create_lease_redis_client(url)
    pool = client.connection_pool

    assert pool.max_connections == 8
    assert pool.connection_kwargs["encoding"] == "utf-8"
    assert pool.connection_kwargs["decode_responses"] is True
    assert pool.connection_kwargs["lib_name"] is None
    assert pool.connection_kwargs["lib_version"] is None
    assert pool.connection_kwargs["health_check_interval"] == 0
    assert pool.connection_kwargs["socket_keepalive"] is True
    assert pool.connection_kwargs["socket_connect_timeout"] == 1.0
    assert pool.connection_kwargs["socket_timeout"] == 1.0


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
async def test_timeout_classification_measures_io_thread_not_main_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Main-loop lag does not mask a real Redis timeout on a healthy I/O thread."""
    monkeypatch.setattr(gate, "ATTEMPT_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(gate, "FAIL_OPEN_AFTER_SECONDS", 0.12)
    monkeypatch.setattr(gate, "RETRY_BACKOFF_SECONDS", 0.01)

    async def hung_acquire(self: LeaseStore, *args: Any, **kwargs: Any) -> Any:
        del self, args, kwargs
        await asyncio.Event().wait()

    monkeypatch.setattr(LeaseStore, "try_acquire", hung_acquire)
    monkeypatch.setattr(LeaseStore, "release", AsyncMock())

    # Main loop reports huge lag (1.0 s), while the I/O thread is responsive.
    main_lag = MagicMock()
    main_lag.max_lag_seconds = MagicMock(return_value=1.0)
    log = MagicMock()

    with (
        patch.object(gate, "resolve_limit", new=AsyncMock(return_value=5)),
        patch.object(gate, "loop_lag", new=main_lag),
        patch.object(gate, "logger", new=log),
    ):
        result = await gate.acquire(
            org_id=ORG_ID,
            resource=ACTIONS,
            lease_id="hung:1:1",
            units=1,
            deadline=_deadline(),
        )

    # Healthy I/O thread + hung Redis -> real outage (fail open), NOT local overload.
    assert result is None
    fail_open_calls = [
        c for c in log.warning.call_args_list if c.args[0] == "concurrency.fail_open"
    ]
    assert len(fail_open_calls) == 1
    assert fail_open_calls[0].kwargs["reason"] == "store_unavailable"
    assert fail_open_calls[0].kwargs["loop_lag_seconds"] == pytest.approx(1.0)
    assert fail_open_calls[0].kwargs["io_loop_lag_seconds"] is not None
    assert (
        fail_open_calls[0].kwargs["io_loop_lag_seconds"]
        < config.TRACECAT__ADMISSION_OVERLOAD_LOOP_LAG_SECONDS
    )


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
async def test_slow_redis_url_arn_lookup_is_shielded_across_attempt_timeouts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow REDIS_URL__ARN lookup finishes once instead of restarting on every retry."""
    monkeypatch.setattr(
        config, "REDIS_URL__ARN", "arn:aws:secretsmanager:us-east-1:0:secret:redis"
    )
    monkeypatch.setattr(gate, "ATTEMPT_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(gate, "FAIL_OPEN_AFTER_SECONDS", 0.08)
    monkeypatch.setattr(gate, "RETRY_BACKOFF_SECONDS", 0.01)
    monkeypatch.setattr(gate, "RELEASE_TIMEOUT_SECONDS", 0.05)

    lookup_calls = 0
    release_lookup = threading.Event()

    def slow_resolve_redis_url() -> str:
        nonlocal lookup_calls
        lookup_calls += 1
        release_lookup.wait(timeout=5.0)
        return "redis://localhost:6379/0"

    fake_client = MagicMock(spec=redis.Redis)
    fake_client.register_script = MagicMock(return_value=AsyncMock(return_value=[1, 1]))
    fake_client.aclose = AsyncMock()
    fake_client.connection_pool = MagicMock()
    fake_client.connection_pool.disconnect = AsyncMock()
    fake_client.connection_pool.connection_kwargs = {}
    create_mock = MagicMock(return_value=fake_client)

    monkeypatch.setattr(leases, "resolve_redis_url", slow_resolve_redis_url)
    monkeypatch.setattr(leases, "create_redis_client", create_mock)

    with patch.object(gate, "resolve_limit", new=AsyncMock(return_value=5)):
        # First call exhausts its attempt/fail-open/release budgets while the
        # single shielded lookup is still in flight.
        first = await gate.acquire(
            org_id=ORG_ID,
            resource=ACTIONS,
            lease_id="slow-arn:1:1",
            units=1,
            deadline=_deadline(),
        )
        assert first is None
        assert lookup_calls == 1
        assert gate._breaker_open_until == 0.0

        # Once the original shielded lookup finishes, the store is cached and
        # the next acquire admits without starting another lookup.
        release_lookup.set()
        second = await gate.acquire(
            org_id=ORG_ID,
            resource=ACTIONS,
            lease_id="slow-arn:2:1",
            units=1,
            deadline=_deadline(),
        )

    assert second is not None
    assert lookup_calls == 1
    assert create_mock.call_count == 1
    assert gate._breaker_open_until == 0.0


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
    monkeypatch.setattr(loop_thread, "STARTUP_TIMEOUT_SECONDS", 0.02)
    release_loop = threading.Event()
    real_new_loop = asyncio.new_event_loop

    def delayed_new_loop() -> asyncio.AbstractEventLoop:
        release_loop.wait(timeout=30)
        return real_new_loop()

    monkeypatch.setattr(loop_thread.asyncio, "new_event_loop", delayed_new_loop)
    bg = BackgroundLoopThread(name="test-startup-timeout-io")
    try:
        with pytest.raises(RuntimeError, match="did not start in time"):
            bg.start()
    finally:
        release_loop.set()
        bg._thread.join(timeout=30)

    assert not bg.is_alive()
    assert bg.closed
    assert [
        t for t in threading.enumerate() if t.name == "test-startup-timeout-io"
    ] == []


@pytest.mark.anyio
async def test_lease_store_queues_bursts_above_max_connections_on_real_pool() -> None:
    """Bursts wider than max_connections wait for a slot instead of failing fast."""
    active = 0
    peak = 0

    async def handle_redis(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        nonlocal active, peak
        try:
            while line := await reader.readline():
                if not line.startswith(b"*"):
                    break
                argc = int(line[1:])
                args: list[bytes] = []
                for _ in range(argc):
                    n = int((await reader.readline())[1:])
                    args.append((await reader.readexactly(n + 2))[:-2])
                cmd = args[0].upper()
                if cmd == b"EVALSHA":
                    active += 1
                    peak = max(peak, active)
                    try:
                        await asyncio.sleep(0.005)
                    finally:
                        active -= 1
                    if len(args) >= 3 and args[2] == b"2" and args[-1].endswith(b"#0"):
                        writer.write(b"*0\r\n")
                    else:
                        writer.write(b"*2\r\n:1\r\n:1\r\n")
                else:
                    writer.write(b"+OK\r\n")
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle_redis, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    client = redis.from_url(
        f"redis://127.0.0.1:{port}/0",
        encoding="utf-8",
        decode_responses=True,
        max_connections=2,
        lib_name=None,
        lib_version=None,
        health_check_interval=0,
    )
    store = LeaseStore(client)
    async with server:
        try:
            admitted = await asyncio.gather(
                *(
                    store.try_acquire(
                        ORG_ID,
                        ACTIONS,
                        f"burst:{i}",
                        units=1,
                        limit=100,
                        ttl_seconds=60,
                    )
                    for i in range(12)
                )
            )
            released = await asyncio.gather(
                *(
                    store.release_and_pop_waiters(
                        ORG_ID, ACTIONS, f"burst:{i}", units=1
                    )
                    for i in range(12)
                )
            )
        finally:
            await client.aclose()

    assert all(isinstance(r, Admitted) for r in admitted)
    assert released == [[] for _ in range(12)]
    assert peak == 2


@pytest.mark.anyio
async def test_try_acquire_wait_timeout_defers_without_release_or_breaker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Timed-out slot waits defer cleanly without tripping the outage breaker."""
    monkeypatch.setattr(leases, "LEASE_STORE_POOL_WAIT_TIMEOUT_SECONDS", 0.03)
    client = redis.Redis(max_connections=1)
    store = LeaseStore(client)

    entered = asyncio.Event()
    unblock = asyncio.Event()

    async def slow_acquire(*args: Any, **kwargs: Any) -> list[int]:
        del args, kwargs
        entered.set()
        await unblock.wait()
        return [1, 1]

    monkeypatch.setattr(store, "_acquire", slow_acquire)
    release_mock = AsyncMock()
    monkeypatch.setattr(store, "release", release_mock)

    holder = asyncio.create_task(
        store.try_acquire(ORG_ID, ACTIONS, "holder", units=1, limit=5, ttl_seconds=60)
    )
    await entered.wait()

    with pytest.raises(LeasePoolExhaustedError):
        await store.try_acquire(
            ORG_ID, ACTIONS, "queued", units=1, limit=5, ttl_seconds=60
        )

    # Gate classifies LeasePoolExhaustedError as local overload: defer, no breaker, no release.
    class _FakeRuntime:
        async def run(self, fn: Any) -> Any:
            async def _get() -> LeaseStore:
                return store

            return await fn(
                _get, MagicMock(max_lag_seconds=MagicMock(return_value=0.0))
            )

    with (
        patch.object(gate, "resolve_limit", new=AsyncMock(return_value=5)),
        patch.object(
            gate,
            "ensure_lease_store_runtime",
            new=AsyncMock(return_value=_FakeRuntime()),
        ),
        pytest.raises(gate.NotAdmittedError) as exc_info,
    ):
        await gate.acquire(
            org_id=ORG_ID,
            resource=ACTIONS,
            lease_id="queued-via-gate",
            units=1,
            deadline=_deadline(),
        )

    assert exc_info.value.reason is NotAdmittedReason.EXECUTOR_OVERLOADED
    assert gate._breaker_open_until == 0.0
    assert gate._consecutive_failures == 0
    release_mock.assert_not_awaited()

    unblock.set()
    assert await holder == Admitted(in_use=1, limit=5)
    await client.aclose()


@pytest.mark.anyio
async def test_release_waits_past_acquire_wait_cap_and_recovers_after_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Releases wait past the acquire wait cap, and cancelled holders free their slot."""
    monkeypatch.setattr(leases, "LEASE_STORE_POOL_WAIT_TIMEOUT_SECONDS", 0.02)
    client = redis.Redis(max_connections=1)
    store = LeaseStore(client)

    entered = asyncio.Event()
    unblock = asyncio.Event()

    async def slow_acquire(*args: Any, **kwargs: Any) -> list[int]:
        del args, kwargs
        entered.set()
        await unblock.wait()
        return [1, 1]

    zrem_mock = AsyncMock(return_value=1)
    monkeypatch.setattr(store, "_acquire", slow_acquire)
    monkeypatch.setattr(client, "zrem", zrem_mock)

    holder = asyncio.create_task(
        store.try_acquire(ORG_ID, ACTIONS, "holder", units=1, limit=5, ttl_seconds=60)
    )
    await entered.wait()

    # Start a release while the single slot is held past the 20 ms acquire wait cap.
    release_task = asyncio.create_task(store.release(ORG_ID, ACTIONS, "held", units=1))
    # A capped acquire queued after the release gives up first, so by then the
    # release has waited longer than the cap too.
    await asyncio.sleep(0)
    with pytest.raises(LeasePoolExhaustedError):
        await store.try_acquire(
            ORG_ID, ACTIONS, "capped", units=1, limit=5, ttl_seconds=60
        )
    assert not release_task.done()

    # Cancelling the in-flight holder frees the slot so the queued release completes.
    holder.cancel()
    with pytest.raises(asyncio.CancelledError):
        await holder

    await asyncio.wait_for(release_task, timeout=1.0)
    zrem_mock.assert_awaited_once()
    await client.aclose()


@pytest.mark.anyio
async def test_slot_wait_does_not_count_against_redis_answer_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An acquire that queued first still gets the full attempt time from Redis."""
    monkeypatch.setattr(gate, "ATTEMPT_TIMEOUT_SECONDS", 0.2)
    client = redis.Redis(max_connections=1)
    store = LeaseStore(client)

    async def answer_within_attempt_time(*args: Any, **kwargs: Any) -> list[int]:
        del args, kwargs
        await asyncio.sleep(0.15)
        return [1, 1]

    monkeypatch.setattr(store, "_acquire", answer_within_attempt_time)
    entered = asyncio.Event()

    async def hold_slot() -> None:
        async with store._slot():
            entered.set()
            await asyncio.sleep(0.15)

    holder = asyncio.create_task(hold_slot())
    await entered.wait()

    class _FakeRuntime:
        async def run(self, fn: Any) -> Any:
            async def _get() -> LeaseStore:
                return store

            return await fn(
                _get, MagicMock(max_lag_seconds=MagicMock(return_value=0.0))
            )

    with patch.object(
        gate, "ensure_lease_store_runtime", new=AsyncMock(return_value=_FakeRuntime())
    ):
        result, lease = await gate._try_admit(
            org_id=ORG_ID,
            resource=ACTIONS,
            lease_id="queued-then-slow",
            units=1,
            limit=5,
            deadline=_deadline(),
            waiter=None,
        )

    await holder
    assert result.admission == Admitted(in_use=1, limit=5)
    assert lease is not None
    await client.aclose()
