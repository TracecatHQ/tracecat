import asyncio
import contextvars
import os
import threading
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Coroutine,
    Iterable,
    Sequence,
)
from concurrent.futures import (
    Executor,
    Future,
    ProcessPoolExecutor,
    ThreadPoolExecutor,
)
from enum import Enum
from typing import Any, TypeVar, overload, override

import cloudpickle

from tracecat import config
from tracecat.logger import logger

T = TypeVar("T")

_BLOCKING_IO_POOL_MIN_WORKERS = 4
_BLOCKING_IO_POOL_MAX_WORKERS = 8
_blocking_io_executor_lock = threading.Lock()
_blocking_io_executor: ThreadPoolExecutor | None = None


def _blocking_io_max_workers() -> int:
    """Return the bounded worker count for the dedicated blocking-I/O pool.

    Tracks executor activity concurrency up to a small cap so concurrent
    sandbox file I/O and large JSON encode/decode overlap without starving the
    event loop's default executor or amplifying GIL contention during bursts.
    """
    return max(
        _BLOCKING_IO_POOL_MIN_WORKERS,
        min(
            _BLOCKING_IO_POOL_MAX_WORKERS,
            config.TRACECAT__EXECUTOR_MAX_CONCURRENT_ACTIVITIES,
        ),
    )


def get_blocking_io_executor() -> ThreadPoolExecutor:
    """Return the dedicated bounded thread pool for sandbox and payload I/O.

    Kept separate from the event loop's default executor so concurrent bursts
    of sandbox file operations and large JSON encode/decode cannot starve
    other callers of ``asyncio.to_thread`` or ``loop.run_in_executor(None, ...)``.
    """
    global _blocking_io_executor
    if _blocking_io_executor is None:
        with _blocking_io_executor_lock:
            if _blocking_io_executor is None:
                _blocking_io_executor = ThreadPoolExecutor(
                    max_workers=_blocking_io_max_workers(),
                    thread_name_prefix="tracecat-blocking-io",
                )
    return _blocking_io_executor


def _before_fork_blocking_io_executor() -> None:
    _blocking_io_executor_lock.acquire()


def _after_fork_parent_blocking_io_executor() -> None:
    _blocking_io_executor_lock.release()


def _reset_blocking_io_executor_after_fork() -> None:
    """Discard any inherited thread pool in a forked child process.

    Worker threads do not survive ``os.fork()``; dropping the stale reference
    and recreating the lock ensures the child lazily spawns its own pool.
    """
    global _blocking_io_executor, _blocking_io_executor_lock
    _blocking_io_executor = None
    _blocking_io_executor_lock = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(
        before=_before_fork_blocking_io_executor,
        after_in_parent=_after_fork_parent_blocking_io_executor,
        after_in_child=_reset_blocking_io_executor_after_fork,
    )


async def drain_future_through_cancellation[T](
    future: asyncio.Future[T],
) -> BaseException | None:
    """Wait through caller cancellation and return any terminal future error.

    Caller cancellation is swallowed while the future is still running. Once
    the future finishes, its own outcome wins: ``None`` on success, otherwise
    the exception it raised (including its own cancellation).
    """
    while not future.done():
        try:
            await asyncio.shield(future)
        except asyncio.CancelledError:
            if not future.cancelled():
                continue
        except Exception:
            pass

    try:
        future.result()
    except (asyncio.CancelledError, Exception) as error:
        return error
    return None


async def rejoin_future_on_cancel[T](future: asyncio.Future[T]) -> T:
    """Shield a future and rejoin it before propagating cancellation."""
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        await drain_future_through_cancellation(future)
        raise


async def rejoin_future_through_cancellation[T](future: asyncio.Future[T]) -> T:
    """Rejoin a future through repeated cancellation without losing failures.

    A pending caller cancellation is propagated only after ``future`` finishes.
    If cleanup also fails, cancellation remains the primary exception and the
    cleanup failure is retained as its cause.
    """
    pending_cancellation: asyncio.CancelledError | None = None
    while not future.done():
        try:
            await asyncio.shield(future)
        except asyncio.CancelledError as e:
            if future.cancelled():
                raise
            pending_cancellation = e
        except BaseException:
            break

    try:
        result = future.result()
    except BaseException as future_error:
        if pending_cancellation is not None:
            raise pending_cancellation from future_error
        raise
    if pending_cancellation is not None:
        raise pending_cancellation
    return result


async def run_blocking_rejoin_on_cancel[T](
    operation: Callable[[], T],
    *,
    executor: Executor | None = None,
) -> T:
    """Run blocking work without abandoning its worker thread.

    Copies the current ``contextvars`` context (matching ``asyncio.to_thread``)
    and runs ``operation`` on ``executor`` (or the loop's default executor when
    ``None``). If the caller is cancelled mid-flight, waits for the worker
    thread to finish before propagating ``CancelledError``.

    Guards worker execution behind a submission barrier so that if
    ``ThreadPoolExecutor.submit`` enqueues the work item before failing to
    start a worker thread (e.g. temporary thread exhaustion), any worker that
    later dequeues the abandoned item skips ``operation`` rather than creating
    unowned resources.
    """
    loop = asyncio.get_running_loop()
    ctx = contextvars.copy_context()
    submit_thread_id = threading.get_ident()
    submission_settled = threading.Event()
    aborted = False

    def _guarded_operation() -> T:
        if threading.get_ident() != submit_thread_id:
            submission_settled.wait()
            if aborted:
                raise RuntimeError("Blocking submission aborted before execution")
        return ctx.run(operation)

    try:
        future = loop.run_in_executor(executor, _guarded_operation)
    except BaseException:
        aborted = True
        submission_settled.set()
        raise
    submission_settled.set()
    return await rejoin_future_on_cancel(future)


def apartial[T](coro: Callable[..., Awaitable[T]], /, *bind_args, **bind_kwargs):
    async def wrapped(*args, **kwargs):
        keywords = {**bind_kwargs, **kwargs}
        return await coro(*bind_args, *args, **keywords)

    return wrapped


@overload
async def gather_or_cancel[T1, T2](
    coro1: Coroutine[Any, Any, T1],
    coro2: Coroutine[Any, Any, T2],
    /,
) -> tuple[T1, T2]: ...


@overload
async def gather_or_cancel[T1, T2, T3](
    coro1: Coroutine[Any, Any, T1],
    coro2: Coroutine[Any, Any, T2],
    coro3: Coroutine[Any, Any, T3],
    /,
) -> tuple[T1, T2, T3]: ...


@overload
async def gather_or_cancel[T](
    *coros: Coroutine[Any, Any, T],
) -> tuple[T, ...]: ...


async def gather_or_cancel(*coros: Coroutine[Any, Any, Any]) -> tuple[Any, ...]:
    """Run coroutines concurrently, cancelling and draining siblings on failure.

    Unlike ``asyncio.TaskGroup``, re-raises the first failing exception directly
    without wrapping it in an ``ExceptionGroup``. Unlike ``asyncio.gather``,
    cancels all unfinished sibling tasks and waits for them to finish before
    propagating the error so no background work outlives the call.
    """
    if not coros:
        return ()

    tasks: list[asyncio.Task[Any]] = []
    scheduled = 0
    try:
        for coro in coros:
            tasks.append(asyncio.create_task(coro))
            scheduled += 1
        return tuple(await asyncio.gather(*tasks))
    except BaseException:
        for unscheduled in coros[scheduled:]:
            unscheduled.close()
        pending = [task for task in tasks if not task.done()]
        for task in pending:
            task.cancel()
        for task in pending:
            await drain_future_through_cancellation(task)
        for task in tasks:
            if not task.cancelled():
                # Retrieve any secondary failure so asyncio does not log
                # "Task exception was never retrieved" without mutating tracebacks.
                task.exception()
        raise


class GatheringTaskGroup[T: Any](asyncio.TaskGroup):
    """Convenience class to gather results from tasks in a task group."""

    def __init__(self):
        super().__init__()
        self.__tasks: list[asyncio.Task[T]] = []

    def create_task(
        self, coro, *, name: str | None = None, context: Any | None = None
    ) -> asyncio.Task[T]:
        task = super().create_task(coro, name=name, context=context)
        self.__tasks.append(task)
        return task

    def results(self) -> list[T]:
        return [task.result() for task in self.__tasks]


def _run_serialized_fn(ser_fn: bytes, /, *args: Any, **kwargs: Any) -> Any:
    # NOTE: This is the raw function
    fn: Callable[..., Any] = cloudpickle.loads(ser_fn)
    udf_args, udf_ctx, *_ = args
    logger.debug(
        "Deserializing function",
        args=args,
        kwargs=kwargs,
        udf_args=udf_args,
        udf_ctx=udf_ctx,
    )

    res = fn(**udf_args)
    return res


class CloudpickleProcessPoolExecutor(ProcessPoolExecutor):
    @override
    def submit(
        self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any
    ) -> Future[Any]:
        # We need to pass the role to the function running in the child process
        logger.info("Serializing function")
        ser_fn = cloudpickle.dumps(fn)
        return super().submit(_run_serialized_fn, ser_fn, *args, **kwargs)


async def cooperative[T](
    it: Iterable[T], *, delay: float = 0
) -> AsyncGenerator[T, None]:
    """Yield items from an iterable in a cooperative manner.

    This is useful for yielding back to the event loop to avoid Temporal deadlock.

    Args:
        it: The iterable to yield items from.
        duration: The duration to sleep between yielding items.
    """
    for item in it:
        yield item
        await asyncio.sleep(delay)


async def cooperative_every[T](
    it: Iterable[T], *, every: int, delay: float = 0
) -> AsyncGenerator[T, None]:
    """Yield items from an iterable and checkpoint every N items.

    This is useful when iterating over large collections where per-item
    checkpoints are unnecessary but the loop should still yield periodically.

    Args:
        it: The iterable to yield items from.
        every: Yield control back to the event loop after this many items.
        delay: The duration to sleep at each checkpoint.
    """
    if every <= 0:
        raise ValueError("'every' must be greater than 0")

    for index, item in enumerate(it, start=1):
        yield item
        if index % every == 0:
            await asyncio.sleep(delay)


class _Unset(Enum):
    TOKEN = "unset"


_UNSET = _Unset.TOKEN


async def map_bounded[T, R](
    items: Sequence[T],
    fn: Callable[[T], Awaitable[R]],
    *,
    max_concurrency: int,
    yield_every: int | None = None,
) -> list[R]:
    """Apply an async function to items with bounded concurrency, preserving order.

    Runs a fixed pool of at most ``min(max_concurrency, len(items))`` worker
    tasks inside an ``asyncio.TaskGroup`` and writes each result directly to
    its fixed index so output order always matches ``items`` regardless of
    completion order. On an ``Exception``, workers stop claiming new indices,
    let in-flight items drain, and raise the failure from the lowest failing
    index so error selection matches serial execution.

    Args:
        items: Sequence of input elements to transform.
        fn: Async callable invoked once per item.
        max_concurrency: Maximum number of concurrent in-flight ``fn`` calls.
        yield_every: Optional cadence (in total processed items across the
            pool) at which the pool yields via ``asyncio.sleep(0)`` so large
            non-suspending batches cannot starve sibling coroutines.

    Returns:
        List of results in the exact index order of ``items``.

    Raises:
        ValueError: If ``max_concurrency`` or ``yield_every`` is not positive.
        RuntimeError: If a worker is cancelled internally without cancelling
            the caller, leaving an output slot unset.
    """
    if max_concurrency <= 0:
        raise ValueError("'max_concurrency' must be greater than 0")
    if yield_every is not None and yield_every <= 0:
        raise ValueError("'yield_every' must be greater than 0")

    total = len(items)
    if total == 0:
        return []

    worker_count = min(max_concurrency, total)
    results: list[R | _Unset] = [_UNSET] * total
    next_idx = 0
    processed = 0
    stopped = False
    first_error: tuple[int, Exception] | None = None
    yield_gate: asyncio.Event | None = None

    async def _worker() -> None:
        nonlocal next_idx, processed, stopped, first_error, yield_gate
        while not stopped:
            while yield_gate is not None:
                await yield_gate.wait()
            if stopped:
                return
            idx = next_idx
            if idx >= total:
                return
            next_idx += 1
            try:
                results[idx] = await fn(items[idx])
            except Exception as exc:
                stopped = True
                if first_error is None or idx < first_error[0]:
                    first_error = (idx, exc)
                return
            processed += 1
            if (
                yield_every is not None
                and processed % yield_every == 0
                and yield_gate is None
            ):
                gate = asyncio.Event()
                yield_gate = gate
                try:
                    await asyncio.sleep(0)
                finally:
                    gate.set()
                    if yield_gate is gate:
                        yield_gate = None

    async with asyncio.TaskGroup() as tg:
        for _ in range(worker_count):
            tg.create_task(_worker())

    if first_error is not None:
        raise first_error[1]

    output: list[R] = []
    for value in results:
        if value is _UNSET:
            raise RuntimeError("map_bounded completed with an unset result slot")
        output.append(value)
    return output


class KeyedSingleFlight[K, V]:
    """Coalesce concurrent async calls for the same key into one shared task."""

    def __init__(self) -> None:
        self._inflight: dict[K, asyncio.Task[V]] = {}

    def _release(self, key: K, task: asyncio.Task[V]) -> None:
        if self._inflight.get(key) is task:
            self._inflight.pop(key, None)
        if not task.cancelled():
            # Consume unhandled exceptions if all shielded callers cancelled.
            task.exception()

    async def run(self, key: K, factory: Callable[[], Coroutine[Any, Any, V]]) -> V:
        """Run ``factory()`` once per key across concurrent callers."""
        task = self._inflight.get(key)
        if task is None or task.done():
            task = asyncio.create_task(factory())
            self._inflight[key] = task
            task.add_done_callback(lambda done, k=key: self._release(k, done))
        return await asyncio.shield(task)
