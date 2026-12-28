"""Redis lease store for per-organization concurrency limits.

Each organization and resource has one sorted set. A lease of ``units`` adds
the members ``<lease_id>#0`` to ``<lease_id>#<units - 1>``; each member's score
is its expiry in Redis server milliseconds. The count in use is the set size
after expired members are pruned.

Beside it sits a waiter set: one entry per run blocked at the limit, scored by
when it joined (Redis microseconds). A refused acquire that names a waiter adds it; an
admitted one removes it, so a run that got in on its own timer isn't woken
later; a release that freed units pops the oldest so the executor can wake that
run. The waiter set never limits anything: the lease set stays the only limit.

Both keys share a Redis Cluster hash tag (the org and resource), so the
scripts that touch both run in one slot.

The scripts read the clock with Redis ``TIME``, so client clocks don't matter.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Self

from redis.exceptions import ConnectionError as RedisConnectionError

from tracecat import config
from tracecat.admission.types import Admitted, Busy, ConcurrencyResource
from tracecat.loop_thread import BackgroundLoopThread
from tracecat.observability.loop_lag import LoopLagSampler
from tracecat.redis.auth import close_redis_client, create_redis_client
from tracecat.redis.client import resolve_redis_url

if TYPE_CHECKING:
    import redis.asyncio as redis
    from redis.commands.core import AsyncScript

    from tracecat.identifiers import OrganizationID

IO_THREAD_NAME: Final = "admission-lease-io"
"""Dedicated background asyncio thread name for admission lease Redis I/O."""

MAX_LEASE_TTL_SECONDS: Final = 45.0
"""Longest a lease lives without renewal; bounds how long a crash holds units."""

LEASE_RENEW_INTERVAL_SECONDS: Final = MAX_LEASE_TTL_SECONDS / 3
"""Longest gap between renewals, so a lease survives two missed ones."""

_KEY_TTL_MS: Final = 180_000
"""Expiry of the whole set, refreshed on every write, so idle keys disappear.

Blocked runs probe at least every 60 s, so their waiter entries outlive a quiet
spell without any lease write.
"""

LEASE_STORE_MAX_CONNECTIONS: Final = 8
"""Small dedicated connection pool for admission lease I/O."""

LEASE_STORE_POOL_WAIT_TIMEOUT_SECONDS: Final = 0.5
"""How long ``try_acquire`` waits for a pool slot before deferring as overloaded."""

LEASE_STORE_SOCKET_CONNECT_TIMEOUT_SECONDS: Final = 1.0
"""TCP connect ceiling for admission lease Redis connections."""

LEASE_STORE_SOCKET_TIMEOUT_SECONDS: Final = 1.0
"""Socket read/write ceiling for admission lease Redis commands."""

# Shared prelude: Redis server time in ms, then prune expired members.
_PRELUDE = """
local key = KEYS[1]
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
redis.call('ZREMRANGEBYSCORE', key, '-inf', now)
"""

# KEYS: lease set, waiter set
# ARGV: lease_id, units, limit, ttl_ms, key_ttl_ms, waiter ('' for none),
#       dequeue_waiter ('1'|'0')
# Returns {admitted (0|1), in_use}. A refusal adds the waiter if it isn't queued;
# an admission removes it only when dequeue_waiter is '1' (a probe admission), so
# an earlier pre-block dispatch or retry never drops a blocked run's waiter entry.
_ACQUIRE_SCRIPT = (
    _PRELUDE
    + """
local lease_id = ARGV[1]
local units = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local expires = now + tonumber(ARGV[4])
local key_ttl = tonumber(ARGV[5])
local waiter = ARGV[6]
local dequeue_waiter = ARGV[7] == '1'

local held = redis.call('ZSCORE', key, lease_id .. '#0')
local count = redis.call('ZCARD', key)
if not held and count + units > limit then
    if waiter ~= '' then
        -- Scored in microseconds, so runs queue in the order they were refused.
        local joined = tonumber(t[1]) * 1000000 + tonumber(t[2])
        redis.call('ZADD', KEYS[2], 'NX', joined, waiter)
        redis.call('PEXPIRE', KEYS[2], key_ttl)
    end
    return {0, count}
end
for i = 0, units - 1 do
    redis.call('ZADD', key, expires, lease_id .. '#' .. i)
end
redis.call('PEXPIRE', key, key_ttl)
if waiter ~= '' and dequeue_waiter then
    redis.call('ZREM', KEYS[2], waiter)
end
return {1, redis.call('ZCARD', key)}
"""
)

# KEYS: lease set, waiter set
# ARGV: lease_id, units, ttl_ms, key_ttl_ms
# Returns 1 if the lease was still held and is now extended, else 0.
# Also refreshes waiter_key's TTL if it exists (PEXPIRE on a missing key is a no-op).
_RENEW_SCRIPT = (
    _PRELUDE
    + """
local lease_id = ARGV[1]
local units = tonumber(ARGV[2])
local expires = now + tonumber(ARGV[3])
local key_ttl = tonumber(ARGV[4])

if not redis.call('ZSCORE', key, lease_id .. '#0') then
    return 0
end
for i = 0, units - 1 do
    redis.call('ZADD', key, 'XX', expires, lease_id .. '#' .. i)
end
redis.call('PEXPIRE', key, key_ttl)
if KEYS[2] and KEYS[2] ~= '' then
    redis.call('PEXPIRE', KEYS[2], key_ttl)
end
return 1
"""
)

# KEYS: lease set, waiter set
# ARGV: the lease's members
# Returns up to ``removed`` oldest waiter members if any lease members were
# removed, else an empty table. A release that removed nothing (a duplicate, or
# a lease already pruned) wakes nobody.
_RELEASE_SCRIPT = """
local removed = redis.call('ZREM', KEYS[1], unpack(ARGV))
if removed == 0 then
    return {}
end
local popped = redis.call('ZPOPMIN', KEYS[2], removed)
local members = {}
for i = 1, #popped, 2 do
    members[#members + 1] = popped[i]
end
return members
"""

# Returns the number of unexpired members.
_IN_USE_SCRIPT = (
    _PRELUDE
    + """
return redis.call('ZCARD', key)
"""
)


def lease_key(org_id: OrganizationID, resource: ConcurrencyResource) -> str:
    """Redis key of an organization's lease set for one resource.

    The braces are a Redis Cluster hash tag shared with ``waiter_key``.
    """
    return f"concurrency:{{{org_id}:{resource.value}}}"


def waiter_key(org_id: OrganizationID, resource: ConcurrencyResource) -> str:
    """Redis key of the runs blocked at an organization's limit for one resource."""
    return f"{lease_key(org_id, resource)}:waiters"


@dataclass(frozen=True, slots=True)
class Waiter:
    """A run blocked at the limit, to wake when units free."""

    workflow_id: str
    run_id: str

    def member(self) -> str:
        # Run IDs are UUIDs, so the first colon separates them from the workflow ID.
        return f"{self.run_id}:{self.workflow_id}"

    @classmethod
    def from_member(cls, member: str | bytes) -> Self | None:
        text = member.decode() if isinstance(member, bytes) else member
        run_id, sep, workflow_id = text.partition(":")
        if not sep or not run_id or not workflow_id:
            return None
        return cls(workflow_id=workflow_id, run_id=run_id)


def _members(lease_id: str, units: int) -> list[str]:
    return [f"{lease_id}#{i}" for i in range(units)]


def _ttl_ms(ttl_seconds: float) -> int:
    return max(1, int(min(ttl_seconds, MAX_LEASE_TTL_SECONDS) * 1000))


class LeasePoolExhaustedError(RedisConnectionError):
    """Raised when every lease Redis connection stays busy past the wait budget."""


class LeaseStore:
    """Atomic lease operations over Redis sorted sets."""

    def __init__(self, client: redis.Redis) -> None:
        self._client = client
        self._acquire: AsyncScript = client.register_script(_ACQUIRE_SCRIPT)
        self._renew: AsyncScript = client.register_script(_RENEW_SCRIPT)
        self._release: AsyncScript = client.register_script(_RELEASE_SCRIPT)
        self._in_use: AsyncScript = client.register_script(_IN_USE_SCRIPT)
        try:
            max_connections = client.connection_pool.max_connections
        except AttributeError:
            max_connections = None
        self._slots: asyncio.Semaphore | None = (
            asyncio.Semaphore(max_connections)
            if isinstance(max_connections, int)
            and not isinstance(max_connections, bool)
            and max_connections > 0
            else None
        )

    @asynccontextmanager
    async def _slot(self, *, wait_timeout: float | None = None) -> AsyncIterator[None]:
        """Wait for a connection slot so bursts queue instead of failing fast."""
        slots = self._slots
        if slots is None:
            yield
            return
        if wait_timeout is not None:
            try:
                async with asyncio.timeout(wait_timeout):
                    await slots.acquire()
            except TimeoutError as exc:
                raise LeasePoolExhaustedError(
                    f"Admission lease pool busy for {wait_timeout:.2f}s"
                ) from exc
        else:
            await slots.acquire()
        try:
            yield
        finally:
            slots.release()

    @classmethod
    async def create(cls) -> ThreadedLeaseStore:
        """Return a thread-bridging handle to the process's cached lease store."""
        return ThreadedLeaseStore(await ensure_lease_store_runtime())

    def pool_exhausted(self) -> bool:
        """Whether every connection in the client's pool is checked out.

        redis-py 7.1's asyncio pool raises a plain ``ConnectionError`` when it
        is full, so callers check the pool rather than the error text. If the
        pool's internals change shape, this answers ``False`` (an outage, the
        old behaviour) instead of raising.
        """
        pool = self._client.connection_pool
        try:
            return len(pool._in_use_connections) >= pool.max_connections
        except (AttributeError, TypeError):
            return False

    async def try_acquire(
        self,
        org_id: OrganizationID,
        resource: ConcurrencyResource,
        lease_id: str,
        *,
        units: int,
        limit: int,
        ttl_seconds: float,
        waiter: Waiter | None = None,
        dequeue_waiter: bool = False,
    ) -> Admitted | Busy:
        """Take ``units`` if they fit under ``limit``; idempotent per lease ID.

        Args:
            org_id: Organization that owns the lease.
            resource: Resource the lease counts against.
            lease_id: Attempt-specific lease ID.
            units: Units to hold; must be between 1 and ``limit``.
            limit: The organization's concurrency limit.
            ttl_seconds: Seconds until the lease expires without renewal,
                capped at ``MAX_LEASE_TTL_SECONDS``.
            waiter: The run to queue for a wake if this is refused. A run is
                queued once; it keeps its place until a release pops it or a
                probe admission removes it.
            dequeue_waiter: Remove ``waiter`` from the queue when this attempt
                is admitted. Set only for an active probe, so an earlier
                non-probe dispatch or retry cannot drop a blocked run's waiter.

        Returns:
            ``Admitted`` or ``Busy``, each with the count in use.
        """
        async with self._slot(wait_timeout=LEASE_STORE_POOL_WAIT_TIMEOUT_SECONDS):
            result = await self._acquire(
                keys=[lease_key(org_id, resource), waiter_key(org_id, resource)],
                args=[
                    lease_id,
                    units,
                    limit,
                    _ttl_ms(ttl_seconds),
                    _KEY_TTL_MS,
                    waiter.member() if waiter is not None else "",
                    "1" if dequeue_waiter else "0",
                ],
            )
        admitted, in_use = int(result[0]), int(result[1])
        if admitted:
            return Admitted(in_use=in_use, limit=limit)
        return Busy(in_use=in_use, limit=limit)

    async def renew(
        self,
        org_id: OrganizationID,
        resource: ConcurrencyResource,
        lease_id: str,
        *,
        units: int,
        ttl_seconds: float,
    ) -> bool:
        """Extend a held lease. Returns ``False`` if it had already expired."""
        async with self._slot():
            result = await self._renew(
                keys=[lease_key(org_id, resource), waiter_key(org_id, resource)],
                args=[lease_id, units, _ttl_ms(ttl_seconds), _KEY_TTL_MS],
            )
        return bool(result)

    async def release(
        self,
        org_id: OrganizationID,
        resource: ConcurrencyResource,
        lease_id: str,
        *,
        units: int,
    ) -> None:
        """Remove a lease. Releasing a missing lease is a no-op."""
        async with self._slot():
            await self._client.zrem(
                lease_key(org_id, resource), *_members(lease_id, units)
            )

    async def release_and_pop_waiters(
        self,
        org_id: OrganizationID,
        resource: ConcurrencyResource,
        lease_id: str,
        *,
        units: int,
    ) -> list[Waiter]:
        """Remove a lease and pop up to one oldest waiter per freed unit.

        Returns:
            The runs to wake in FIFO order, or ``[]`` if nothing was freed or
            nobody waits.
        """
        async with self._slot():
            members = await self._release(
                keys=[lease_key(org_id, resource), waiter_key(org_id, resource)],
                args=_members(lease_id, units),
            )
        if not members:
            return []
        return [
            waiter
            for member in members
            if (waiter := Waiter.from_member(member)) is not None
        ]

    async def pop_waiter(
        self, org_id: OrganizationID, resource: ConcurrencyResource
    ) -> Waiter | None:
        """Pop the oldest waiter, for a wake whose run had already closed."""
        async with self._slot():
            popped = await self._client.zpopmin(waiter_key(org_id, resource), 1)
        if not popped:
            return None
        member, _score = popped[0]
        return Waiter.from_member(member)

    async def in_use(
        self, org_id: OrganizationID, resource: ConcurrencyResource
    ) -> int:
        """Count unexpired units held for an organization and resource."""
        async with self._slot():
            result = await self._in_use(keys=[lease_key(org_id, resource)], args=[])
        return int(result)


def create_lease_redis_client(url: str) -> redis.Redis:
    """Build the dedicated small-pool Redis client for admission leases.

    Skips ``CLIENT SETINFO`` handshake commands (``lib_name=None``,
    ``lib_version=None``) and periodic checkout ``PING``s
    (``health_check_interval=0``) so the 8-connection pool avoids extra round
    trips; ``socket_keepalive=True`` and bounded connect/read timeouts handle
    dead sockets.
    """
    return create_redis_client(
        url,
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


class LeaseStoreRuntime:
    """Process-wide dedicated I/O thread and cached ``LeaseStore``."""

    def __init__(self, *, name: str = IO_THREAD_NAME) -> None:
        self._io = BackgroundLoopThread(name=name)
        self._client: redis.Redis | None = None
        self._store: LeaseStore | None = None
        self._init_task: asyncio.Task[LeaseStore] | None = None

    @property
    def closed(self) -> bool:
        """Whether shutdown has been initiated."""
        return self._io.closed

    @property
    def loop_lag(self) -> LoopLagSampler:
        """The ``LoopLagSampler`` running on the I/O thread's event loop."""
        return self._io.loop_lag

    def is_alive(self) -> bool:
        """Whether the underlying I/O thread is alive."""
        return self._io.is_alive()

    def current_io_loop_lag_seconds(self) -> float | None:
        """Recent loop lag of the I/O thread, safe to read from any thread."""
        return self._io.current_loop_lag_seconds()

    def start(self) -> None:
        """Start the underlying background event-loop thread."""
        self._io.start()

    async def _init_store_on_io_loop(self) -> LeaseStore:
        url = (
            await asyncio.to_thread(resolve_redis_url)
            if config.REDIS_URL__ARN
            else resolve_redis_url()
        )
        if self._io.closed:
            raise RuntimeError("Admission lease I/O runtime is closed")
        client = create_lease_redis_client(url)
        self._client = client
        self._store = LeaseStore(client)
        return self._store

    def _on_init_done(self, task: asyncio.Task[LeaseStore]) -> None:
        if self._init_task is task:
            self._init_task = None
        if not task.cancelled():
            # Mark any exception retrieved even if every waiter timed out.
            task.exception()

    async def _get_store_on_io_loop(self) -> LeaseStore:
        """Return the cached ``LeaseStore``, initializing it on the I/O loop.

        Initialization is shielded in a single shared task so a slow
        ``REDIS_URL__ARN`` Secrets Manager lookup survives individual caller
        attempt timeouts instead of restarting on every retry.
        """
        if self._store is not None:
            return self._store
        task = self._init_task
        if task is None or task.done():
            task = asyncio.create_task(self._init_store_on_io_loop())
            self._init_task = task
            task.add_done_callback(self._on_init_done)
        return await asyncio.shield(task)

    async def run[T](
        self,
        fn: Callable[
            [Callable[[], Awaitable[LeaseStore]], LoopLagSampler], Awaitable[T]
        ],
    ) -> T:
        """Run ``fn(get_store, io_loop_lag)`` inside the dedicated I/O thread."""
        return await self._io.run(
            lambda: fn(self._get_store_on_io_loop, self._io.loop_lag)
        )

    async def run_store_op[T](
        self,
        op: Callable[[LeaseStore], Awaitable[T]],
        *,
        timeout_seconds: float | None = None,
    ) -> T:
        """Run one ``LeaseStore`` operation inside the I/O thread.

        When ``timeout_seconds`` is set, the timeout is enforced inside the I/O
        thread's event loop rather than on the caller's loop.
        """

        async def _execute() -> T:
            if timeout_seconds is not None:
                async with asyncio.timeout(timeout_seconds):
                    store = await self._get_store_on_io_loop()
                    return await op(store)
            store = await self._get_store_on_io_loop()
            return await op(store)

        return await self._io.run(_execute)

    async def _close_client_on_io_loop(self) -> None:
        init_task = self._init_task
        self._init_task = None
        if init_task is not None and not init_task.done():
            init_task.cancel()
            with suppress(BaseException):
                await init_task
        client = self._client
        self._client = None
        self._store = None
        if client is not None:
            await close_redis_client(client)

    async def aclose(self) -> None:
        """Close the Redis client and pool on the I/O loop and join the thread."""
        await self._io.aclose(on_loop_shutdown=self._close_client_on_io_loop)


class ThreadedLeaseStore:
    """Async handle that runs every ``LeaseStore`` method on ``LeaseStoreRuntime``."""

    def __init__(self, runtime: LeaseStoreRuntime) -> None:
        self._runtime = runtime

    async def try_acquire(
        self,
        org_id: OrganizationID,
        resource: ConcurrencyResource,
        lease_id: str,
        *,
        units: int,
        limit: int,
        ttl_seconds: float,
        waiter: Waiter | None = None,
        dequeue_waiter: bool = False,
        timeout_seconds: float | None = None,
    ) -> Admitted | Busy:
        """Take ``units`` if they fit under ``limit`` on the I/O thread."""
        return await self._runtime.run_store_op(
            lambda store: store.try_acquire(
                org_id,
                resource,
                lease_id,
                units=units,
                limit=limit,
                ttl_seconds=ttl_seconds,
                waiter=waiter,
                dequeue_waiter=dequeue_waiter,
            ),
            timeout_seconds=timeout_seconds,
        )

    async def renew(
        self,
        org_id: OrganizationID,
        resource: ConcurrencyResource,
        lease_id: str,
        *,
        units: int,
        ttl_seconds: float,
        timeout_seconds: float | None = None,
    ) -> bool:
        """Extend a held lease on the I/O thread."""
        return await self._runtime.run_store_op(
            lambda store: store.renew(
                org_id,
                resource,
                lease_id,
                units=units,
                ttl_seconds=ttl_seconds,
            ),
            timeout_seconds=timeout_seconds,
        )

    async def release(
        self,
        org_id: OrganizationID,
        resource: ConcurrencyResource,
        lease_id: str,
        *,
        units: int,
        timeout_seconds: float | None = None,
    ) -> None:
        """Remove a lease on the I/O thread."""
        await self._runtime.run_store_op(
            lambda store: store.release(org_id, resource, lease_id, units=units),
            timeout_seconds=timeout_seconds,
        )

    async def release_and_pop_waiters(
        self,
        org_id: OrganizationID,
        resource: ConcurrencyResource,
        lease_id: str,
        *,
        units: int,
        timeout_seconds: float | None = None,
    ) -> list[Waiter]:
        """Remove a lease and pop up to one oldest waiter per freed unit."""
        return await self._runtime.run_store_op(
            lambda store: store.release_and_pop_waiters(
                org_id, resource, lease_id, units=units
            ),
            timeout_seconds=timeout_seconds,
        )

    async def pop_waiter(
        self,
        org_id: OrganizationID,
        resource: ConcurrencyResource,
        *,
        timeout_seconds: float | None = None,
    ) -> Waiter | None:
        """Pop the oldest waiter on the I/O thread."""
        return await self._runtime.run_store_op(
            lambda store: store.pop_waiter(org_id, resource),
            timeout_seconds=timeout_seconds,
        )

    async def in_use(
        self,
        org_id: OrganizationID,
        resource: ConcurrencyResource,
        *,
        timeout_seconds: float | None = None,
    ) -> int:
        """Count unexpired units held for an organization and resource."""
        return await self._runtime.run_store_op(
            lambda store: store.in_use(org_id, resource),
            timeout_seconds=timeout_seconds,
        )


_runtime_lock = threading.Lock()
_runtime: LeaseStoreRuntime | None = None


def get_lease_store_runtime() -> LeaseStoreRuntime:
    """Return the process-wide lease-store I/O runtime, starting it lazily."""
    global _runtime
    if (runtime := _runtime) is not None and not runtime.closed:
        return runtime
    with _runtime_lock:
        if (runtime := _runtime) is not None and not runtime.closed:
            return runtime
        runtime = LeaseStoreRuntime()
        runtime.start()
        _runtime = runtime
        return runtime


async def ensure_lease_store_runtime() -> LeaseStoreRuntime:
    """Return the process-wide runtime without blocking the caller's loop on cold start."""
    if (runtime := _runtime) is not None and not runtime.closed:
        return runtime
    return await asyncio.to_thread(get_lease_store_runtime)


def current_io_loop_lag_seconds() -> float | None:
    """Recent loop lag of the admission I/O thread, or ``None`` if not started."""
    if (runtime := _runtime) is None or runtime.closed:
        return None
    return runtime.current_io_loop_lag_seconds()


async def shutdown_lease_store() -> None:
    """Close the process-wide lease-store Redis pool and stop its I/O thread."""
    global _runtime
    with _runtime_lock:
        runtime = _runtime
        _runtime = None
    if runtime is not None:
        await runtime.aclose()
