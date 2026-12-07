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
async def test_acquire_admits_under_limit_and_refuses_at_limit(
    store: LeaseStore, org_id: uuid.UUID
) -> None:
    first = await store.try_acquire(
        org_id, ACTIONS, "a", units=1, limit=2, ttl_seconds=30
    )
    second = await store.try_acquire(
        org_id, ACTIONS, "b", units=1, limit=2, ttl_seconds=30
    )
    third = await store.try_acquire(
        org_id, ACTIONS, "c", units=1, limit=2, ttl_seconds=30
    )

    assert first == Admitted(in_use=1, limit=2)
    assert second == Admitted(in_use=2, limit=2)
    assert third == Busy(in_use=2, limit=2)
    assert await store.in_use(org_id, ACTIONS) == 2


@pytest.mark.anyio
async def test_units_are_reserved_together(
    store: LeaseStore, client: redis.Redis, org_id: uuid.UUID
) -> None:
    wide = await store.try_acquire(
        org_id, ACTIONS, "wide", units=3, limit=4, ttl_seconds=30
    )
    too_wide = await store.try_acquire(
        org_id, ACTIONS, "two", units=2, limit=4, ttl_seconds=30
    )
    fits = await store.try_acquire(
        org_id, ACTIONS, "one", units=1, limit=4, ttl_seconds=30
    )

    assert wide == Admitted(in_use=3, limit=4)
    assert too_wide == Busy(in_use=3, limit=4)
    assert fits == Admitted(in_use=4, limit=4)
    members = await client.zrange(lease_key(org_id, ACTIONS), 0, -1)
    assert sorted(members) == ["one#0", "wide#0", "wide#1", "wide#2"]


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
async def test_release_removes_every_unit(
    store: LeaseStore, client: redis.Redis, org_id: uuid.UUID
) -> None:
    await store.try_acquire(org_id, ACTIONS, "a", units=3, limit=5, ttl_seconds=30)
    await store.try_acquire(org_id, ACTIONS, "b", units=1, limit=5, ttl_seconds=30)

    await store.release(org_id, ACTIONS, "a", units=3)
    await store.release(org_id, ACTIONS, "missing", units=2)

    assert await client.zrange(lease_key(org_id, ACTIONS), 0, -1) == ["b#0"]


@pytest.mark.anyio
async def test_expired_leases_are_pruned(
    store: LeaseStore, client: redis.Redis, org_id: uuid.UUID
) -> None:
    await store.try_acquire(
        org_id, ACTIONS, "crashed", units=1, limit=1, ttl_seconds=0.05
    )
    assert (
        await store.try_acquire(
            org_id, ACTIONS, "next", units=1, limit=1, ttl_seconds=30
        )
    ) == Busy(in_use=1, limit=1)

    await asyncio.sleep(0.1)

    assert await store.in_use(org_id, ACTIONS) == 0
    assert (
        await store.try_acquire(
            org_id, ACTIONS, "next", units=1, limit=1, ttl_seconds=30
        )
    ) == Admitted(in_use=1, limit=1)
    assert await client.zscore(lease_key(org_id, ACTIONS), "crashed#0") is None
    # The whole set expires when idle.
    assert await client.pttl(lease_key(org_id, ACTIONS)) > 0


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
async def test_busy_registers_a_run_once_and_keeps_its_place(
    store: LeaseStore, client: redis.Redis, org_id: uuid.UUID
) -> None:
    await _fill(store, org_id, "held")
    first, second = _waiter("first"), _waiter("second")

    for lease_id, waiter in [("a1", first), ("b1", second), ("a2", first)]:
        assert await store.try_acquire(
            org_id, ACTIONS, lease_id, units=1, limit=1, ttl_seconds=30, waiter=waiter
        ) == Busy(in_use=1, limit=1)
    # Refused without opting in: it must not touch the waiters.
    assert await store.try_acquire(
        org_id, ACTIONS, "c", units=1, limit=1, ttl_seconds=30
    ) == Busy(in_use=1, limit=1)

    key = waiter_key(org_id, ACTIONS)
    # One entry per run, in the order each run first joined.
    assert await client.zrange(key, 0, -1) == [first.member(), second.member()]
    assert await client.pttl(key) > 0


@pytest.mark.anyio
async def test_admission_takes_the_run_off_the_queue(
    store: LeaseStore, client: redis.Redis, org_id: uuid.UUID
) -> None:
    """A run admitted on its own timer is gone, so the next release wakes a real waiter."""
    stale, waiting = _waiter("stale"), _waiter("waiting")
    await _fill(store, org_id, "held")
    for lease_id, waiter in [("probe", stale), ("other", waiting)]:
        await store.try_acquire(
            org_id, ACTIONS, lease_id, units=1, limit=1, ttl_seconds=30, waiter=waiter
        )
    # The slot frees without a wake (a plain release), and the stale run's
    # timer probe gets in.
    await store.release(org_id, ACTIONS, "held", units=1)

    admitted = await store.try_acquire(
        org_id,
        ACTIONS,
        "probe-2",
        units=1,
        limit=1,
        ttl_seconds=30,
        waiter=stale,
        dequeue_waiter=True,
    )

    assert admitted == Admitted(in_use=1, limit=1)
    assert await client.zrange(waiter_key(org_id, ACTIONS), 0, -1) == [waiting.member()]
    assert await store.release_and_pop_waiters(org_id, ACTIONS, "probe-2", units=1) == [
        waiting
    ]


@pytest.mark.anyio
async def test_admission_without_a_waiter_leaves_the_queue_alone(
    store: LeaseStore, client: redis.Redis, org_id: uuid.UUID
) -> None:
    waiter = _waiter("w")
    await _fill(store, org_id, "held")
    await store.try_acquire(
        org_id, ACTIONS, "probe", units=1, limit=1, ttl_seconds=30, waiter=waiter
    )
    await store.release(org_id, ACTIONS, "held", units=1)

    assert await store.try_acquire(
        org_id, ACTIONS, "plain", units=1, limit=1, ttl_seconds=30
    ) == Admitted(in_use=1, limit=1)

    assert await client.zrange(waiter_key(org_id, ACTIONS), 0, -1) == [waiter.member()]


@pytest.mark.anyio
async def test_non_probe_admission_leaves_blocked_waiter_on_queue(
    store: LeaseStore, client: redis.Redis, org_id: uuid.UUID
) -> None:
    """An earlier pre-block dispatch or retry getting admitted must not drop the waiter."""
    run = _waiter("same-run")
    await _fill(store, org_id, "held")
    assert await store.try_acquire(
        org_id, ACTIONS, "blocked-branch", units=1, limit=1, ttl_seconds=30, waiter=run
    ) == Busy(in_use=1, limit=1)
    await store.release(org_id, ACTIONS, "held", units=1)

    # Non-probe admission (dequeue_waiter=False) from the same run keeps run queued.
    assert await store.try_acquire(
        org_id,
        ACTIONS,
        "earlier-dispatch",
        units=1,
        limit=1,
        ttl_seconds=30,
        waiter=run,
        dequeue_waiter=False,
    ) == Admitted(in_use=1, limit=1)

    assert await client.zrange(waiter_key(org_id, ACTIONS), 0, -1) == [run.member()]


@pytest.mark.anyio
async def test_renew_refreshes_waiter_key_ttl_when_present(
    store: LeaseStore, client: redis.Redis, org_id: uuid.UUID
) -> None:
    """Renewing a held lease refreshes waiter_key TTL without creating missing keys."""
    w_key = waiter_key(org_id, ACTIONS)
    await store.try_acquire(org_id, ACTIONS, "held", units=1, limit=1, ttl_seconds=30)

    # No waiter key yet: renew must not create one.
    assert await store.renew(org_id, ACTIONS, "held", units=1, ttl_seconds=30) is True
    assert await client.exists(w_key) == 0

    # Queue a waiter and shrink waiter_key TTL to 5 s, then renew the held lease.
    waiter = _waiter("waiting")
    assert await store.try_acquire(
        org_id, ACTIONS, "b1", units=1, limit=1, ttl_seconds=30, waiter=waiter
    ) == Busy(in_use=1, limit=1)
    await client.pexpire(w_key, 5_000)
    assert await client.pttl(w_key) <= 5_000

    # Renewing an expired/missing lease does not refresh waiter_key TTL.
    assert (
        await store.renew(org_id, ACTIONS, "missing", units=1, ttl_seconds=30) is False
    )
    assert await client.pttl(w_key) <= 5_000

    # Renewing the held lease extends waiter_key TTL back toward _KEY_TTL_MS (180 s).
    assert await store.renew(org_id, ACTIONS, "held", units=1, ttl_seconds=30) is True
    assert await client.pttl(w_key) > 100_000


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


def _crc16(data: bytes) -> int:
    """CRC16-XMODEM, the checksum Redis Cluster hashes keys with."""
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else crc << 1
            crc &= 0xFFFF
    return crc


def _cluster_slot(key: str) -> int:
    """Redis Cluster slot of a key, honouring a ``{...}`` hash tag."""
    if (start := key.find("{")) != -1:
        end = key.find("}", start + 1)
        if end > start + 1:
            key = key[start + 1 : end]
    return _crc16(key.encode()) % 16384


def test_cluster_slot_matches_the_redis_reference_vector() -> None:
    # From the Redis Cluster spec: "123456789" hashes to 0x31C3.
    assert _crc16(b"123456789") == 0x31C3
    assert _cluster_slot("{user1000}.following") == _cluster_slot(
        "{user1000}.followers"
    )


@pytest.mark.parametrize("resource", list(ConcurrencyResource))
def test_lease_and_waiter_keys_share_a_cluster_slot(
    resource: ConcurrencyResource,
) -> None:
    org_id = uuid.UUID("00000000-0000-4000-8000-000000000222")
    lease, waiters = lease_key(org_id, resource), waiter_key(org_id, resource)

    assert lease == f"concurrency:{{{org_id}:{resource.value}}}"
    assert waiters == f"{lease}:waiters"
    assert _cluster_slot(lease) == _cluster_slot(waiters)
    # The tag holds the org and resource, so orgs still spread across slots.
    other = lease_key(uuid.UUID("00000000-0000-4000-8000-000000000333"), resource)
    assert _cluster_slot(other) != _cluster_slot(lease)


@pytest.mark.anyio
async def test_release_pops_the_oldest_waiter_only_when_it_freed_units(
    store: LeaseStore, client: redis.Redis, org_id: uuid.UUID
) -> None:
    await _fill(store, org_id, "a", "b")
    first, second = _waiter("first"), _waiter("second")
    for lease_id, waiter in [("x", first), ("y", second)]:
        await store.try_acquire(
            org_id, ACTIONS, lease_id, units=1, limit=2, ttl_seconds=30, waiter=waiter
        )

    popped = await store.release_and_pop_waiters(org_id, ACTIONS, "a", units=1)
    duplicate = await store.release_and_pop_waiters(org_id, ACTIONS, "a", units=1)
    missing = await store.release_and_pop_waiters(org_id, ACTIONS, "nope", units=3)

    assert popped == [first]
    assert duplicate == []
    assert missing == []
    assert await client.zrange(waiter_key(org_id, ACTIONS), 0, -1) == [second.member()]
    assert await client.zrange(lease_key(org_id, ACTIONS), 0, -1) == ["b#0"]
    # The next release pops the next run; then nobody is left.
    assert await store.release_and_pop_waiters(org_id, ACTIONS, "b", units=1) == [
        second
    ]
    assert await store.in_use(org_id, ACTIONS) == 0
    assert await client.exists(waiter_key(org_id, ACTIONS)) == 0


@pytest.mark.anyio
async def test_multi_unit_release_pops_one_waiter_per_freed_unit(
    store: LeaseStore, client: redis.Redis, org_id: uuid.UUID
) -> None:
    """Releasing a 4-unit for_each lease pops up to 4 queued single-unit runs."""
    assert await store.try_acquire(
        org_id, ACTIONS, "for-each", units=4, limit=4, ttl_seconds=30
    ) == Admitted(in_use=4, limit=4)
    waiters = [_waiter(f"run-{i}") for i in range(4)]
    for i, waiter in enumerate(waiters):
        assert await store.try_acquire(
            org_id, ACTIONS, f"q-{i}", units=1, limit=4, ttl_seconds=30, waiter=waiter
        ) == Busy(in_use=4, limit=4)

    popped = await store.release_and_pop_waiters(org_id, ACTIONS, "for-each", units=4)

    assert popped == waiters
    assert await store.in_use(org_id, ACTIONS) == 0
    assert await client.exists(waiter_key(org_id, ACTIONS)) == 0

    # With 5 queued runs and a 4-unit release, the oldest 4 pop and the 5th stays queued.
    assert await store.try_acquire(
        org_id, ACTIONS, "for-each-2", units=4, limit=4, ttl_seconds=30
    ) == Admitted(in_use=4, limit=4)
    five = [_waiter(f"five-{i}") for i in range(5)]
    for i, waiter in enumerate(five):
        assert await store.try_acquire(
            org_id, ACTIONS, f"f-{i}", units=1, limit=4, ttl_seconds=30, waiter=waiter
        ) == Busy(in_use=4, limit=4)

    assert (
        await store.release_and_pop_waiters(org_id, ACTIONS, "for-each-2", units=4)
        == five[:4]
    )
    assert await client.zrange(waiter_key(org_id, ACTIONS), 0, -1) == [five[4].member()]

    # With fewer queued runs than freed units (1 left, 4 freed), only the waiting run pops.
    assert await store.try_acquire(
        org_id, ACTIONS, "for-each-3", units=4, limit=4, ttl_seconds=30
    ) == Admitted(in_use=4, limit=4)
    assert await store.release_and_pop_waiters(
        org_id, ACTIONS, "for-each-3", units=4
    ) == [five[4]]
    assert await client.exists(waiter_key(org_id, ACTIONS)) == 0


@pytest.mark.anyio
async def test_retry_probe_admission_leaves_sibling_waiter_on_queue(
    store: LeaseStore, client: redis.Redis, org_id: uuid.UUID
) -> None:
    """Attempt-2 probe retry (dequeue_waiter=False) preserves a blocked sibling's waiter."""
    run = _waiter("multi-branch")
    await _fill(store, org_id, "held")
    # Attempt 1 is admitted with dequeue_waiter=True, then a sibling bounces and re-queues.
    await store.release(org_id, ACTIONS, "held", units=1)
    assert await store.try_acquire(
        org_id,
        ACTIONS,
        "probe-1:1",
        units=1,
        limit=1,
        ttl_seconds=30,
        waiter=run,
        dequeue_waiter=True,
    ) == Admitted(in_use=1, limit=1)
    assert await store.try_acquire(
        org_id, ACTIONS, "sibling-branch", units=1, limit=1, ttl_seconds=30, waiter=run
    ) == Busy(in_use=1, limit=1)
    assert await client.zrange(waiter_key(org_id, ACTIONS), 0, -1) == [run.member()]

    # Attempt 1 releases without popping, then Temporal retries as attempt 2 with
    # dequeue_waiter=False: the sibling's waiter entry stays on the queue.
    await store.release(org_id, ACTIONS, "probe-1:1", units=1)
    assert await store.try_acquire(
        org_id,
        ACTIONS,
        "probe-1:2",
        units=1,
        limit=1,
        ttl_seconds=30,
        waiter=run,
        dequeue_waiter=False,
    ) == Admitted(in_use=1, limit=1)
    assert await client.zrange(waiter_key(org_id, ACTIONS), 0, -1) == [run.member()]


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
async def test_plain_release_never_pops(
    store: LeaseStore, client: redis.Redis, org_id: uuid.UUID
) -> None:
    waiter = _waiter("w")
    await _fill(store, org_id, "held")
    await store.try_acquire(
        org_id, ACTIONS, "probe", units=1, limit=1, ttl_seconds=30, waiter=waiter
    )

    await store.release(org_id, ACTIONS, "held", units=1)

    assert await client.zrange(waiter_key(org_id, ACTIONS), 0, -1) == [waiter.member()]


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
