"""Dedicated background asyncio thread for off-main-loop I/O and subprocesses.

Executor event loops can stall briefly under heavy activity bursts. Running
admission Redis I/O (and its attempt timeouts and loop-lag sampler) on a
dedicated background asyncio thread keeps main-loop stalls from looking like
Redis outages and tripping the pod-wide fail-open breaker. Per-action executor
subprocesses also reuse this thread lifecycle with CPython's standard
``SelectorEventLoop`` so process starts use ``vfork()`` off ``uvloop``.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import os
import threading
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Final

from tracecat.concurrency import drain_future_through_cancellation
from tracecat.logger import logger
from tracecat.observability.loop_lag import LoopLagSampler

IO_THREAD_NAME: Final = "admission-lease-io"
STARTUP_TIMEOUT_SECONDS: Final = 5.0
SHUTDOWN_TIMEOUT_SECONDS: Final = 5.0
_PENDING_TASK_DRAIN_SECONDS: Final = 1.0


@dataclass(frozen=True, slots=True)
class _CallSuccess[T]:
    value: T


@dataclass(frozen=True, slots=True)
class _CallFailure:
    error: BaseException


type _CallOutcome[T] = _CallSuccess[T] | _CallFailure


@dataclass(slots=True)
class _SubmissionState[T]:
    cancelled: bool = False
    task: asyncio.Task[T] | None = None


async def _invoke[T](coro_factory: Callable[[], Awaitable[T]]) -> T:
    return await coro_factory()


class BackgroundLoopThread:
    """Dedicated daemon thread running an asyncio event loop."""

    def __init__(
        self,
        *,
        name: str = IO_THREAD_NAME,
        loop_factory: Callable[[], asyncio.AbstractEventLoop] | None = None,
        enable_loop_lag: bool = True,
    ) -> None:
        self._name = name
        self._pid = os.getpid()
        self._loop_factory = loop_factory
        self._enable_loop_lag = enable_loop_lag
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_lag = LoopLagSampler()
        self._started = threading.Event()
        self._startup_error: BaseException | None = None
        self._state_lock = threading.Lock()
        self._closing = False
        self._closed = False
        self._active_count = 0
        self._drained = threading.Event()
        self._drained.set()
        self._thread = threading.Thread(target=self._run_loop, name=name, daemon=True)

    @property
    def pid(self) -> int:
        """Process ID in which this background thread was created."""
        return self._pid

    @property
    def loop_lag(self) -> LoopLagSampler:
        """The ``LoopLagSampler`` running on this thread's event loop."""
        return self._loop_lag

    @property
    def closed(self) -> bool:
        """Whether shutdown has been initiated."""
        return self._closing or self._closed

    def is_alive(self) -> bool:
        """Whether the background thread is currently running."""
        return self._thread.is_alive()

    def current_loop_lag_seconds(self) -> float | None:
        """Recent loop lag on this I/O thread, safe to read from any thread."""
        return self._loop_lag.current_lag_seconds()

    def start(self) -> None:
        """Start the background thread and wait until its event loop is ready."""
        self._thread.start()
        if not self._started.wait(timeout=STARTUP_TIMEOUT_SECONDS):
            with self._state_lock:
                self._closing = True
                self._closed = True
                loop = self._loop
            if loop is not None and not loop.is_closed():
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(loop.stop)
            self._thread.join(timeout=1.0)
            raise RuntimeError(
                f"Background asyncio thread {self._name!r} did not start in time"
            )
        if self._startup_error is not None:
            self._thread.join(timeout=1.0)
            raise RuntimeError(
                f"Background asyncio thread {self._name!r} failed during startup"
            ) from self._startup_error

    def _on_loop_started(self) -> None:
        with self._state_lock:
            closed = self._closed
            loop = self._loop
        if closed:
            if loop is not None and not loop.is_closed():
                loop.stop()
            return
        if self._enable_loop_lag:
            self._loop_lag.start()
        self._started.set()

    def _run_loop(self) -> None:
        loop: asyncio.AbstractEventLoop | None = None
        try:
            loop = (
                self._loop_factory()
                if self._loop_factory is not None
                else asyncio.new_event_loop()
            )
            asyncio.set_event_loop(loop)
            with self._state_lock:
                if self._closed:
                    return
                self._loop = loop
            loop.call_soon(self._on_loop_started)
            loop.run_forever()
        except BaseException as exc:
            self._startup_error = exc
            self._started.set()
            logger.exception(
                "Background asyncio thread crashed",
                thread_name=self._name,
            )
        finally:
            with self._state_lock:
                self._closing = True
                self._closed = True
            if loop is not None:
                try:
                    pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                    for task in pending:
                        task.cancel()
                    if pending:
                        loop.run_until_complete(
                            asyncio.wait(pending, timeout=_PENDING_TASK_DRAIN_SECONDS)
                        )
                    loop.run_until_complete(loop.shutdown_asyncgens())
                    loop.run_until_complete(loop.shutdown_default_executor())
                finally:
                    asyncio.set_event_loop(None)
                    loop.close()

    def _finish_active(self) -> None:
        with self._state_lock:
            self._active_count -= 1
            if self._active_count == 0:
                self._drained.set()

    def _request_cancel[T](
        self,
        state: _SubmissionState[T],
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        with self._state_lock:
            state.cancelled = True
            task = state.task
        if task is not None and not loop.is_closed():
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(task.cancel)

    async def _run_rejoin_on_cancel[T](
        self,
        coro_factory: Callable[[], Awaitable[T]],
    ) -> T:
        ctx = contextvars.copy_context()
        with self._state_lock:
            if (
                self._closing
                or self._closed
                or self._loop is None
                or self._loop.is_closed()
            ):
                raise RuntimeError(
                    f"Background asyncio thread {self._name!r} is closed"
                )
            loop = self._loop
            self._active_count += 1
            self._drained.clear()

        done_future: concurrent.futures.Future[_CallOutcome[T]] = (
            concurrent.futures.Future()
        )
        state: _SubmissionState[T] = _SubmissionState()

        def _on_task_done(finished: asyncio.Task[T]) -> None:
            try:
                if not done_future.done():
                    if finished.cancelled():
                        done_future.set_result(_CallFailure(asyncio.CancelledError()))
                    elif (exc := finished.exception()) is not None:
                        done_future.set_result(_CallFailure(exc))
                    else:
                        done_future.set_result(_CallSuccess(finished.result()))
            finally:
                self._finish_active()

        async def _runner() -> T:
            with self._state_lock:
                already_cancelled = state.cancelled
            if already_cancelled:
                raise asyncio.CancelledError
            return await coro_factory()

        def _schedule_on_loop() -> None:
            with self._state_lock:
                already_cancelled = state.cancelled
            if already_cancelled:
                done_future.set_result(_CallFailure(asyncio.CancelledError()))
                self._finish_active()
                return
            try:
                task = loop.create_task(_runner(), context=ctx)
                # Attach before publishing or cancelling: a task cancelled before
                # its first step never enters its coroutine's try/finally, so
                # the done callback is the single guaranteed settlement point.
                task.add_done_callback(_on_task_done)
            except BaseException as exc:
                done_future.set_result(_CallFailure(exc))
                self._finish_active()
                return
            with self._state_lock:
                state.task = task
                cancel_now = state.cancelled
            if cancel_now:
                task.cancel()

        try:
            loop.call_soon_threadsafe(_schedule_on_loop)
        except BaseException:
            self._finish_active()
            raise

        main_fut = asyncio.wrap_future(done_future)
        pending_cancel: asyncio.CancelledError | None = None
        while not main_fut.done():
            try:
                await asyncio.shield(main_fut)
            except asyncio.CancelledError as exc:
                pending_cancel = exc
                self._request_cancel(state, loop)

        outcome = main_fut.result()
        if isinstance(outcome, _CallFailure):
            if pending_cancel is not None:
                if isinstance(outcome.error, asyncio.CancelledError):
                    raise pending_cancel
                raise pending_cancel from outcome.error
            raise outcome.error
        if pending_cancel is not None:
            raise pending_cancel
        return outcome.value

    async def run[T](
        self,
        coro_factory: Callable[[], Awaitable[T]],
        *,
        wait_on_cancel: bool = False,
    ) -> T:
        """Execute ``coro_factory()`` on this thread's loop and await the result.

        When ``wait_on_cancel`` is True, propagates caller ``contextvars`` and
        waits for the background task's cleanup to finish before propagating
        caller ``CancelledError``.
        """
        if os.getpid() != self._pid:
            raise RuntimeError(
                f"Background asyncio thread {self._name!r} cannot be used after fork"
            )

        loop = self._loop
        if loop is not None:
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None
            if running_loop is loop:
                return await coro_factory()

        if wait_on_cancel:
            return await self._run_rejoin_on_cancel(coro_factory)

        coro = _invoke(coro_factory)
        try:
            with self._state_lock:
                if (
                    self._closing
                    or self._closed
                    or self._loop is None
                    or self._loop.is_closed()
                ):
                    raise RuntimeError(
                        f"Background asyncio thread {self._name!r} is closed"
                    )
                cfut: concurrent.futures.Future[T] = asyncio.run_coroutine_threadsafe(
                    coro, self._loop
                )
        except BaseException:
            coro.close()
            raise
        return await asyncio.wrap_future(cfut)

    async def _shutdown_on_loop(
        self, on_loop_shutdown: Callable[[], Awaitable[None]] | None
    ) -> None:
        if self._enable_loop_lag:
            await self._loop_lag.stop()
        if on_loop_shutdown is not None:
            try:
                await on_loop_shutdown()
            except Exception as exc:
                logger.warning(
                    "Background asyncio thread shutdown callback failed",
                    thread_name=self._name,
                    error=str(exc),
                )
        current = asyncio.current_task()
        pending = {
            task
            for task in asyncio.all_tasks()
            if task is not current and not task.done()
        }
        if pending:
            for task in pending:
                task.cancel()
            await asyncio.wait(pending, timeout=_PENDING_TASK_DRAIN_SECONDS)

    async def aclose(
        self,
        on_loop_shutdown: Callable[[], Awaitable[None]] | None = None,
        *,
        drain: bool = False,
        drain_timeout_seconds: float = SHUTDOWN_TIMEOUT_SECONDS,
    ) -> None:
        """Stop accepting new work, clean up, and join the background thread.

        When ``drain`` is True, waits up to ``drain_timeout_seconds`` for
        in-flight ``wait_on_cancel`` operations to finish before stopping the
        loop. Even if the drain times out or ``aclose`` is cancelled during
        drain, the loop is still stopped so shutdown never strands the thread
        or blocks downstream teardown.
        """
        if os.getpid() != self._pid:
            return

        with self._state_lock:
            if self._closed or (self._closing and not drain):
                return
            self._closing = True
            if not drain:
                self._closed = True
            loop = self._loop

        if loop is None or not self._thread.is_alive():
            with self._state_lock:
                self._closed = True
            return

        if drain:
            try:
                drained = await asyncio.to_thread(
                    self._drained.wait, drain_timeout_seconds
                )
                if not drained:
                    with self._state_lock:
                        remaining = self._active_count
                    logger.warning(
                        "Background asyncio thread still had active work after drain timeout",
                        thread_name=self._name,
                        timeout_seconds=drain_timeout_seconds,
                        active_count=remaining,
                    )
            finally:
                with self._state_lock:
                    self._closed = True
                if not loop.is_closed():
                    with suppress(RuntimeError):
                        loop.call_soon_threadsafe(loop.stop)
                await drain_future_through_cancellation(
                    asyncio.ensure_future(
                        asyncio.to_thread(self._thread.join, SHUTDOWN_TIMEOUT_SECONDS)
                    )
                )
                if self._thread.is_alive():
                    logger.warning(
                        "Background asyncio thread did not exit within shutdown timeout",
                        thread_name=self._name,
                        timeout_seconds=SHUTDOWN_TIMEOUT_SECONDS,
                    )
            return

        shutdown_coro = self._shutdown_on_loop(on_loop_shutdown)
        try:
            if not loop.is_closed():
                cfut = asyncio.run_coroutine_threadsafe(shutdown_coro, loop)
                try:
                    async with asyncio.timeout(SHUTDOWN_TIMEOUT_SECONDS):
                        await asyncio.wrap_future(cfut)
                except Exception as exc:
                    cfut.cancel()
                    logger.warning(
                        "Background asyncio thread resource cleanup did not finish cleanly",
                        thread_name=self._name,
                        error=str(exc),
                    )
            else:
                shutdown_coro.close()
        except RuntimeError:
            shutdown_coro.close()

        if not loop.is_closed():
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(loop.stop)

        await asyncio.to_thread(self._thread.join, SHUTDOWN_TIMEOUT_SECONDS)
        if self._thread.is_alive():
            logger.warning(
                "Background asyncio thread did not exit within shutdown timeout",
                thread_name=self._name,
                timeout_seconds=SHUTDOWN_TIMEOUT_SECONDS,
            )
