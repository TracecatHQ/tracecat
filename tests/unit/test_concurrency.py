import asyncio
import contextvars
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest

from tracecat.concurrency import (
    GatheringTaskGroup,
    _reset_blocking_io_executor_after_fork,
    apartial,
    cooperative,
    cooperative_every,
    drain_future_through_cancellation,
    gather_or_cancel,
    get_blocking_io_executor,
    map_bounded,
    rejoin_future_through_cancellation,
    run_blocking_rejoin_on_cancel,
)


@pytest.mark.anyio
async def test_gathering_task_group():
    # Create a GatheringTaskGroup instance

    # Create some mock coroutines
    async def mock_coroutine(value):
        await asyncio.sleep(0)
        return value

    # Add the coroutines to the task group
    async with GatheringTaskGroup() as group:
        for coro in [mock_coroutine(i) for i in range(5)]:
            group.create_task(coro)

    # Check the results
    assert group.results() == [0, 1, 2, 3, 4]


@pytest.mark.anyio
async def test_apartial():
    async def mock_coroutine(a, b, c):
        await asyncio.sleep(0)
        return a + b + c

    partial_coroutine = apartial(mock_coroutine, 1, 2, c=3)
    result = await partial_coroutine()
    assert result == 6

    partial_coroutine = apartial(mock_coroutine, 1, c=3)
    result = await partial_coroutine(2)
    assert result == 6

    partial_coroutine = apartial(mock_coroutine, 1, 2)
    result = await partial_coroutine(3)
    assert result == 6


# Fixtures for cooperative() tests
@pytest.fixture
def sample_data():
    return [1, 2, 3, 4, 5]


# Basic functionality tests
@pytest.mark.anyio
async def test_cooperative_basic_list(sample_data):
    """Test cooperative() with a basic list."""
    result = []
    async for item in cooperative(sample_data):
        result.append(item)

    assert result == sample_data


# Timing and cooperation tests
@pytest.mark.anyio
async def test_cooperative_default_delay():
    """Test cooperative() with default delay (0)."""
    items = [1, 2, 3]

    with patch("asyncio.sleep") as mock_sleep:
        mock_sleep.return_value = None

        result = []
        async for item in cooperative(items):
            result.append(item)

        # Should call sleep after each item
        assert mock_sleep.call_count == len(items)
        # All calls should be with delay=0
        for call in mock_sleep.call_args_list:
            assert call[0] == (0,)


@pytest.mark.anyio
async def test_cooperative_every_sleep_frequency():
    """Test that cooperative_every() sleeps once per checkpoint."""
    items = [1, 2, 3, 4, 5]

    with patch("asyncio.sleep") as mock_sleep:
        mock_sleep.return_value = None

        result = []
        async for item in cooperative_every(items, every=2):
            result.append(item)

        assert result == items
        assert mock_sleep.call_count == 2
        for call in mock_sleep.call_args_list:
            assert call[0] == (0,)


@pytest.mark.anyio
async def test_cooperative_every_invalid_frequency():
    """Test cooperative_every() validates the checkpoint frequency."""
    with pytest.raises(ValueError, match="'every' must be greater than 0"):
        async for _ in cooperative_every([1, 2, 3], every=0):
            pass


@pytest.mark.anyio
async def test_cooperative_generator_exception():
    """Test cooperative() behavior when source generator raises exception."""

    def failing_generator():
        yield 1
        yield 2
        raise ValueError("Generator error")
        yield 3  # This should not be reached

    result = []
    with pytest.raises(ValueError, match="Generator error"):
        async for item in cooperative(failing_generator()):
            result.append(item)

    # Should have yielded items before the exception
    assert result == [1, 2]


@pytest.mark.anyio
async def test_cooperative_with_custom_delay_validation():
    """Test that custom delays are actually applied."""
    items = [1, 2, 3]
    delay = 0.01

    start_time = time.perf_counter()
    result = []
    async for item in cooperative(items, delay=delay):
        result.append(item)
    total_time = time.perf_counter() - start_time

    # Should take at least the total delay time (allowing for some timing variance)
    expected_min_time = delay * len(items) * 0.5  # 50% tolerance for timing variance
    assert total_time >= expected_min_time
    assert result == items


@pytest.mark.anyio
async def test_drain_future_returns_failure_after_repeated_cancellation() -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    cleanup_error = RuntimeError("cleanup failed")

    async def operation() -> None:
        started.set()
        await release.wait()
        raise cleanup_error

    operation_task = asyncio.create_task(operation())
    draining_task = asyncio.create_task(
        drain_future_through_cancellation(operation_task)
    )
    await started.wait()

    draining_task.cancel()
    await asyncio.sleep(0)
    draining_task.cancel()
    await asyncio.sleep(0)
    assert not draining_task.done()

    release.set()
    assert await draining_task is cleanup_error


@pytest.mark.anyio
async def test_drain_future_ignores_cancellation_racing_success() -> None:
    """A completed future's success wins over racing caller cancellation."""
    fut = asyncio.get_running_loop().create_future()
    draining_task = asyncio.create_task(drain_future_through_cancellation(fut))
    await asyncio.sleep(0)

    fut.set_result(None)
    draining_task.cancel()
    assert await draining_task is None


@pytest.mark.anyio
async def test_drain_future_reports_failure_racing_cancellation() -> None:
    """A completed future's failure wins over racing caller cancellation."""
    fut = asyncio.get_running_loop().create_future()
    draining_task = asyncio.create_task(drain_future_through_cancellation(fut))
    await asyncio.sleep(0)

    error = RuntimeError("cleanup failed")
    fut.set_exception(error)
    draining_task.cancel()
    assert await draining_task is error


@pytest.mark.anyio
async def test_drain_future_reports_cancelled_future() -> None:
    """A future's own cancellation is returned as its terminal outcome."""
    fut = asyncio.get_running_loop().create_future()
    draining_task = asyncio.create_task(drain_future_through_cancellation(fut))
    await asyncio.sleep(0)

    fut.cancel()
    draining_task.cancel()
    result = await draining_task
    assert isinstance(result, asyncio.CancelledError)


@pytest.mark.anyio
async def test_rejoin_future_finishes_through_repeated_cancellation() -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()

    async def operation() -> None:
        started.set()
        await release.wait()
        finished.set()

    operation_task = asyncio.create_task(operation())
    joining_task = asyncio.create_task(
        rejoin_future_through_cancellation(operation_task)
    )
    await started.wait()

    joining_task.cancel()
    await asyncio.sleep(0)
    joining_task.cancel()
    await asyncio.sleep(0)
    assert not joining_task.done()

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await joining_task
    assert finished.is_set()


@pytest.mark.anyio
async def test_rejoin_future_chains_cleanup_failure_from_cancellation() -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    cleanup_error = RuntimeError("cleanup failed")

    async def operation() -> None:
        started.set()
        await release.wait()
        raise cleanup_error

    operation_task = asyncio.create_task(operation())
    joining_task = asyncio.create_task(
        rejoin_future_through_cancellation(operation_task)
    )
    await started.wait()

    joining_task.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError) as raised:
        await joining_task
    assert raised.value.__cause__ is cleanup_error


@pytest.mark.anyio
async def test_map_bounded_preserves_order_bounds_concurrency_and_yields() -> None:
    """Randomized delays preserve index order, respect max_concurrency, and yield on cadence."""
    rng = random.Random(2756)
    delays = [rng.uniform(0.001, 0.012) for _ in range(48)]
    delays[0], delays[-1] = 0.02, 0.0005

    in_flight = 0
    peak_in_flight = 0

    async def _process(item: int) -> str | None:
        nonlocal in_flight, peak_in_flight
        in_flight += 1
        peak_in_flight = max(peak_in_flight, in_flight)
        try:
            await asyncio.sleep(delays[item])
            return None if item % 7 == 0 else f"item-{item}"
        finally:
            in_flight -= 1

    results = await map_bounded(list(range(48)), _process, max_concurrency=8)
    assert results == [None if i % 7 == 0 else f"item-{i}" for i in range(48)]
    assert 1 < peak_in_flight <= 8

    # Pool-wide yield_every lets a sibling coroutine tick across non-suspending batches.
    ticks = 0
    done = False

    async def _ticker() -> None:
        nonlocal ticks
        while not done:
            ticks += 1
            await asyncio.sleep(0)

    async def _identity(item: int) -> int:
        return item

    ticker = asyncio.create_task(_ticker())
    try:
        out = await map_bounded(
            list(range(80)), _identity, max_concurrency=8, yield_every=16
        )
    finally:
        done = True
        await ticker

    assert out == list(range(80))
    assert ticks >= 5


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("max_concurrency", "yield_every"),
    [(0, None), (-1, None), (4, 0), (4, -5)],
)
async def test_map_bounded_rejects_non_positive_bounds(
    max_concurrency: int,
    yield_every: int | None,
) -> None:
    async def _noop(item: int) -> int:
        return item

    with pytest.raises(ValueError, match="must be greater than 0"):
        await map_bounded(
            [1, 2], _noop, max_concurrency=max_concurrency, yield_every=yield_every
        )


@pytest.mark.anyio
async def test_map_bounded_raises_lowest_index_error_and_drains_in_flight() -> None:
    """Slow error at item 1 wins over fast error at item 10; in-flight items drain."""
    item_10_failed = asyncio.Event()
    started: set[int] = set()
    finished: set[int] = set()
    cancelled: set[int] = set()

    async def _work(item: int) -> int:
        started.add(item)
        try:
            if item == 10:
                item_10_failed.set()
                raise RuntimeError("fast error B")
            if item == 1:
                await item_10_failed.wait()
                await asyncio.sleep(0.01)
                raise ValueError("slow error A")
            await item_10_failed.wait()
            finished.add(item)
            return item
        except asyncio.CancelledError:
            cancelled.add(item)
            raise

    with pytest.raises(ValueError, match="slow error A"):
        await map_bounded(list(range(24)), _work, max_concurrency=12)

    assert not cancelled
    assert started == set(range(11))
    assert finished == set(range(11)) - {1, 10}


@pytest.mark.anyio
async def test_map_bounded_propagates_caller_cancellation_to_workers() -> None:
    """Cancelling the outer task propagates CancelledError and stops all workers."""
    all_running = asyncio.Event()
    running = 0
    cancelled = 0

    async def _wait(_item: int) -> int:
        nonlocal running, cancelled
        running += 1
        if running == 4:
            all_running.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled += 1
            raise
        return 0

    task = asyncio.create_task(map_bounded(list(range(10)), _wait, max_concurrency=4))
    await all_running.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert cancelled == 4


@pytest.mark.anyio
async def test_run_blocking_rejoin_on_cancel_uses_dedicated_pool_and_preserves_context() -> (
    None
):
    """Explicit executor runs off-loop on the named pool and copies contextvars."""
    var: contextvars.ContextVar[str] = contextvars.ContextVar("test_var", default="")
    token = var.set("propagated")
    loop_thread_id = threading.get_ident()
    pool = get_blocking_io_executor()

    try:

        def _capture() -> tuple[int, str, str]:
            return (
                threading.get_ident(),
                threading.current_thread().name,
                var.get(),
            )

        worker_id, worker_name, seen_var = await run_blocking_rejoin_on_cancel(
            _capture,
            executor=pool,
        )
    finally:
        var.reset(token)

    assert worker_id != loop_thread_id
    assert worker_name.startswith("tracecat-blocking-io")
    assert seen_var == "propagated"
    assert 4 <= pool._max_workers <= 8


@pytest.mark.anyio
async def test_run_blocking_rejoin_on_cancel_waits_for_worker_on_repeated_cancel() -> (
    None
):
    """Caller cancellation joins the worker thread before propagating."""
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def _blocking() -> None:
        started.set()
        release.wait(timeout=5)
        finished.set()

    task = asyncio.create_task(
        run_blocking_rejoin_on_cancel(_blocking, executor=get_blocking_io_executor())
    )
    assert await asyncio.to_thread(started.wait, 5)

    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    assert not finished.is_set()

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set()


@pytest.mark.anyio
async def test_blocking_io_executor_resets_after_fork() -> None:
    """After-fork reset drops any inherited pool so a child spawns a fresh one."""
    before = get_blocking_io_executor()
    _reset_blocking_io_executor_after_fork()
    after = get_blocking_io_executor()

    assert after is not before
    result = await run_blocking_rejoin_on_cancel(lambda: 42, executor=after)
    assert result == 42
    before.shutdown(wait=False)


@pytest.mark.anyio
async def test_run_blocking_aborts_queued_work_if_thread_start_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A queued item whose Thread.start() fails must never run on a later worker."""
    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="test-abort")
    abandoned_ran: list[bool] = []
    real_start = threading.Thread.start

    def fail_once(self: threading.Thread) -> None:
        monkeypatch.setattr(threading.Thread, "start", real_start)
        raise RuntimeError("can't start new thread")

    try:
        monkeypatch.setattr(threading.Thread, "start", fail_once)
        with pytest.raises(RuntimeError, match="can't start new thread"):
            await run_blocking_rejoin_on_cancel(
                lambda: abandoned_ran.append(True),
                executor=pool,
            )

        # Restore thread creation and submit harmless work so a worker drains
        # the pool's queue; the abandoned submission must be skipped.
        assert await run_blocking_rejoin_on_cancel(lambda: "ok", executor=pool) == "ok"
        assert abandoned_ran == []
    finally:
        pool.shutdown(wait=True)


@pytest.mark.anyio
async def test_gather_or_cancel_returns_results_in_input_order() -> None:
    """Results preserve coroutine input order regardless of completion order."""
    release_first = asyncio.Event()

    async def first() -> str:
        await asyncio.wait_for(release_first.wait(), timeout=1.0)
        return "first"

    async def second() -> int:
        release_first.set()
        return 2

    assert await gather_or_cancel() == ()
    a, b = await gather_or_cancel(first(), second())
    assert (a, b) == ("first", 2)


@pytest.mark.anyio
async def test_gather_or_cancel_cancels_siblings_and_propagates_original_error() -> (
    None
):
    """A failing sibling cancels and drains other tasks without ExceptionGroup wrapping."""
    sibling_started = asyncio.Event()
    sibling_cleaned_up = asyncio.Event()

    async def failing() -> str:
        await asyncio.wait_for(sibling_started.wait(), timeout=1.0)
        raise ValueError("boom")

    async def slow_sibling() -> str:
        sibling_started.set()
        try:
            await asyncio.sleep(60)
        finally:
            sibling_cleaned_up.set()
        return "unreachable"

    with pytest.raises(ValueError, match="^boom$"):
        await gather_or_cancel(failing(), slow_sibling())

    assert sibling_cleaned_up.is_set()


@pytest.mark.anyio
async def test_gather_or_cancel_drains_children_on_outer_cancellation() -> None:
    """Cancelling the caller cancels and awaits all child tasks before returning."""
    child_started = asyncio.Event()
    child_cleaned_up = asyncio.Event()

    async def child() -> None:
        child_started.set()
        try:
            await asyncio.sleep(60)
        finally:
            child_cleaned_up.set()

    parent = asyncio.create_task(gather_or_cancel(child(), child()))
    await asyncio.wait_for(child_started.wait(), timeout=1.0)
    parent.cancel()
    with pytest.raises(asyncio.CancelledError):
        await parent

    assert child_cleaned_up.is_set()
