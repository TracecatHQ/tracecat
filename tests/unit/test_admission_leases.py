"""Lease store scripts against a real Redis."""

from __future__ import annotations

import asyncio
import os
import threading
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import redis.asyncio as redis

from tracecat import config
from tracecat.admission import gate, limits
from tracecat.admission.io_thread import IO_THREAD_NAME
from tracecat.admission.leases import (
    LeaseStore,
    Waiter,
    lease_key,
    shutdown_lease_store,
    waiter_key,
)
from tracecat.admission.types import Admitted, Busy, ConcurrencyResource
from tracecat.feature_flags.enums import FeatureFlag
from tracecat.redis import client as redis_client_module

ACTIONS = ConcurrencyResource.ACTIONS


@pytest.fixture
async def client(redis_server: None) -> AsyncIterator[redis.Redis]:
    del redis_server
    redis_client = redis.Redis.from_url(os.environ["REDIS_URL"], decode_responses=True)
    yield redis_client
    await redis_client.aclose()


@pytest.fixture
def store(client: redis.Redis) -> LeaseStore:
    return LeaseStore(client)


@pytest.fixture
def org_id() -> uuid.UUID:
    return uuid.uuid4()


@pytest.mark.anyio
async def test_acquire_is_idempotent_per_lease_id(
    store: LeaseStore, org_id: uuid.UUID
) -> None:
    await store.try_acquire(org_id, ACTIONS, "a", units=2, limit=2, ttl_seconds=30)

    # The org is full, but the same attempt retrying its acquire still holds it.
    again = await store.try_acquire(
        org_id, ACTIONS, "a", units=2, limit=2, ttl_seconds=30
    )

    assert again == Admitted(in_use=2, limit=2)
    assert await store.in_use(org_id, ACTIONS) == 2


@pytest.mark.anyio
async def test_renew_extends_held_lease_only(
    store: LeaseStore, client: redis.Redis, org_id: uuid.UUID
) -> None:
    key = lease_key(org_id, ACTIONS)
    await store.try_acquire(org_id, ACTIONS, "a", units=2, limit=5, ttl_seconds=5)
    before = await client.zscore(key, "a#1")

    renewed = await store.renew(org_id, ACTIONS, "a", units=2, ttl_seconds=60)
    missing = await store.renew(org_id, ACTIONS, "nope", units=1, ttl_seconds=60)

    after = await client.zscore(key, "a#1")
    assert renewed is True
    assert missing is False
    assert before is not None and after is not None
    assert after - before > 50_000
    # Renewal never adds members.
    assert await client.zscore(key, "nope#0") is None


@pytest.mark.anyio
async def test_orgs_and_resources_are_separate(
    store: LeaseStore, org_id: uuid.UUID
) -> None:
    other_org = uuid.uuid4()
    await store.try_acquire(org_id, ACTIONS, "a", units=1, limit=1, ttl_seconds=30)

    other = await store.try_acquire(
        other_org, ACTIONS, "a", units=1, limit=1, ttl_seconds=30
    )
    tools = await store.try_acquire(
        org_id, ConcurrencyResource.TOOL_CALLS, "a", units=1, limit=1, ttl_seconds=30
    )

    assert other == Admitted(in_use=1, limit=1)
    assert tools == Admitted(in_use=1, limit=1)


def _waiter(name: str) -> Waiter:
    return Waiter(workflow_id=f"wf_{name}/exec_{name}", run_id=str(uuid.uuid4()))


async def _fill(store: LeaseStore, org_id: uuid.UUID, *lease_ids: str) -> None:
    for lease_id in lease_ids:
        await store.try_acquire(
            org_id, ACTIONS, lease_id, units=1, limit=len(lease_ids), ttl_seconds=30
        )


@pytest.mark.anyio
async def test_wide_acquire_without_a_waiter_never_joins_the_queue(
    store: LeaseStore, client: redis.Redis, org_id: uuid.UUID
) -> None:
    """How the executor sends a multi-unit for_each: it waits on its own timer."""
    await _fill(store, org_id, "a", "b", "c", "d")
    await store.release(org_id, ACTIONS, "a", units=1)

    for attempt in range(3):
        assert await store.try_acquire(
            org_id, ACTIONS, f"wide-{attempt}", units=4, limit=4, ttl_seconds=30
        ) == Busy(in_use=3, limit=4)

    assert await client.exists(waiter_key(org_id, ACTIONS)) == 0
    # Once the slots drain, its timer probe gets in.
    for lease_id in ("b", "c", "d"):
        assert (
            await store.release_and_pop_waiters(org_id, ACTIONS, lease_id, units=1)
            == []
        )
    assert await store.try_acquire(
        org_id, ACTIONS, "wide-3", units=4, limit=4, ttl_seconds=30
    ) == Admitted(in_use=4, limit=4)


@pytest.mark.anyio
async def test_attempt_2_probe_after_attempt_1_crash_with_older_waiters_pops_in_fifo_order(
    store: LeaseStore, client: redis.Redis, org_id: uuid.UUID
) -> None:
    """If attempt 1 dies before acquiring with older waiters ahead, attempt 2's
    un-dequeued entry stays in FIFO order behind older waiters until drained."""
    older, crashed_probe = _waiter("older"), _waiter("crashed-probe")
    await _fill(store, org_id, "h1", "h2")
    # Older run joins first, then crashed_probe joins second.
    assert await store.try_acquire(
        org_id, ACTIONS, "o-1", units=1, limit=2, ttl_seconds=30, waiter=older
    ) == Busy(in_use=2, limit=2)
    assert await store.try_acquire(
        org_id, ACTIONS, "c-1", units=1, limit=2, ttl_seconds=30, waiter=crashed_probe
    ) == Busy(in_use=2, limit=2)

    # One slot frees without popping; attempt 1 of crashed_probe never ran the Lua
    # script, and attempt 2 is admitted with dequeue_waiter=False.
    await store.release(org_id, ACTIONS, "h1", units=1)
    assert await store.try_acquire(
        org_id,
        ACTIONS,
        "probe-c:2",
        units=1,
        limit=2,
        ttl_seconds=30,
        waiter=crashed_probe,
        dequeue_waiter=False,
    ) == Admitted(in_use=2, limit=2)
    # The stale entry sits behind older (original ZADD NX score), not ahead of it.
    assert await client.zrange(waiter_key(org_id, ACTIONS), 0, -1) == [
        older.member(),
        crashed_probe.member(),
    ]

    # First release pops older; next release pops crashed_probe, draining the queue.
    assert await store.release_and_pop_waiters(org_id, ACTIONS, "h2", units=1) == [
        older
    ]
    assert await store.release_and_pop_waiters(
        org_id, ACTIONS, "probe-c:2", units=1
    ) == [crashed_probe]
    assert await client.exists(waiter_key(org_id, ACTIONS)) == 0


@pytest.mark.anyio
async def test_pop_waiter_takes_the_next_run(
    store: LeaseStore, org_id: uuid.UUID
) -> None:
    await _fill(store, org_id, "held")
    first, second = _waiter("first"), _waiter("second")
    for lease_id, waiter in [("x", first), ("y", second)]:
        await store.try_acquire(
            org_id, ACTIONS, lease_id, units=1, limit=1, ttl_seconds=30, waiter=waiter
        )

    assert await store.pop_waiter(org_id, ACTIONS) == first
    assert await store.pop_waiter(org_id, ACTIONS) == second
    assert await store.pop_waiter(org_id, ACTIONS) is None


def test_waiter_member_round_trips_a_workflow_id_with_colons() -> None:
    waiter = Waiter(workflow_id="wf_a/exec_b:c", run_id=str(uuid.uuid4()))

    assert Waiter.from_member(waiter.member()) == waiter
    assert Waiter.from_member(waiter.member().encode()) == waiter
    assert Waiter.from_member("no-separator") is None


@pytest.mark.anyio
async def test_gate_acquires_against_real_redis_while_main_loop_is_blocked(
    redis_server: None,
    org_id: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real-Redis regression: blocking the main loop > 2 s still acquires and releases."""
    del redis_server
    monkeypatch.setattr(
        config, "TRACECAT__FEATURE_FLAGS", {FeatureFlag.WORKFLOW_CONCURRENCY_LIMITS}
    )
    monkeypatch.setattr(redis_client_module, "REDIS_URL", os.environ["REDIS_URL"])
    gate.reset_breaker()
    limits.clear_limits_cache()
    await shutdown_lease_store()

    entered = threading.Event()
    observed_threads: list[str] = []
    real_try_acquire = LeaseStore.try_acquire

    async def tracked_try_acquire(self: LeaseStore, *args: Any, **kwargs: Any) -> Any:
        observed_threads.append(threading.current_thread().name)
        entered.set()
        await asyncio.sleep(0.05)
        return await real_try_acquire(self, *args, **kwargs)

    monkeypatch.setattr(LeaseStore, "try_acquire", tracked_try_acquire)

    async def block_main_loop() -> None:
        while not entered.is_set():
            await asyncio.sleep(0.001)
        time.sleep(gate.FAIL_OPEN_AFTER_SECONDS + 0.1)

    try:
        with patch.object(gate, "resolve_limit", new=AsyncMock(return_value=5)):
            acquire_task = asyncio.create_task(
                gate.acquire(
                    org_id=org_id,
                    resource=ACTIONS,
                    lease_id="real-redis-regression:1:1",
                    units=1,
                    deadline=datetime.now(UTC) + timedelta(minutes=5),
                )
            )
            blocker_task = asyncio.create_task(block_main_loop())
            lease, _ = await asyncio.gather(acquire_task, blocker_task)

        assert observed_threads == [IO_THREAD_NAME]
        assert lease is not None
        assert gate._breaker_open_until == 0.0
        store = await LeaseStore.create()
        assert await store.in_use(org_id, ACTIONS) == 1
        await lease.release()
        assert await store.in_use(org_id, ACTIONS) == 0
    finally:
        await shutdown_lease_store()
        gate.reset_breaker()
        limits.clear_limits_cache()
        assert [t for t in threading.enumerate() if t.name == IO_THREAD_NAME] == []
