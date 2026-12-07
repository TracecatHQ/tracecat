"""Dedicated background asyncio thread for admission lease Redis I/O.

Executor event loops can stall briefly under heavy activity bursts. Running
admission Redis I/O (and its attempt timeouts and loop-lag sampler) on a
dedicated background asyncio thread keeps main-loop stalls from looking like
Redis outages and tripping the pod-wide fail-open breaker.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
from collections.abc import Awaitable, Callable
from typing import Final

from tracecat.logger import logger
from tracecat.observability.loop_lag import LoopLagSampler

IO_THREAD_NAME: Final = "admission-lease-io"
STARTUP_TIMEOUT_SECONDS: Final = 5.0
SHUTDOWN_TIMEOUT_SECONDS: Final = 5.0
_PENDING_TASK_DRAIN_SECONDS: Final = 1.0


async def _invoke[T](coro_factory: Callable[[], Awaitable[T]]) -> T:
    return await coro_factory()


class BackgroundLoopThread:
    """Dedicated daemon thread running an asyncio event loop and lag sampler."""

    def __init__(self, *, name: str = IO_THREAD_NAME) -> None:
        self._name = name
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_lag = LoopLagSampler()
        self._started = threading.Event()
        self._startup_error: BaseException | None = None
        self._state_lock = threading.Lock()
        self._closed = False
        self._thread = threading.Thread(target=self._run_loop, name=name, daemon=True)

    @property
    def loop_lag(self) -> LoopLagSampler:
        """The ``LoopLagSampler`` running on this thread's event loop."""
        return self._loop_lag

    @property
    def closed(self) -> bool:
        """Whether shutdown has been initiated."""
        return self._closed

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
                self._closed = True
                loop = self._loop
            if loop is not None and not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(loop.stop)
                except RuntimeError:
                    pass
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
        self._loop_lag.start()
        self._started.set()

    def _run_loop(self) -> None:
        loop: asyncio.AbstractEventLoop | None = None
        try:
            loop = asyncio.new_event_loop()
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
                "Admission lease I/O thread crashed",
                thread_name=self._name,
            )
        finally:
            with self._state_lock:
                self._closed = True
            if loop is not None:
                try:
                    pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                    for task in pending:
                        task.cancel()
                    if pending:
                        loop.run_until_complete(
                            asyncio.gather(*pending, return_exceptions=True)
                        )
                    loop.run_until_complete(loop.shutdown_asyncgens())
                    loop.run_until_complete(loop.shutdown_default_executor())
                finally:
                    asyncio.set_event_loop(None)
                    loop.close()

    async def run[T](self, coro_factory: Callable[[], Awaitable[T]]) -> T:
        """Execute ``coro_factory()`` on this thread's loop and await the result."""
        loop = self._loop
        if loop is not None:
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None
            if running_loop is loop:
                return await coro_factory()

        coro = _invoke(coro_factory)
        try:
            with self._state_lock:
                if self._closed or self._loop is None or self._loop.is_closed():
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
        await self._loop_lag.stop()
        if on_loop_shutdown is not None:
            try:
                await on_loop_shutdown()
            except Exception as exc:
                logger.warning(
                    "Admission lease I/O shutdown callback failed",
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
        self, on_loop_shutdown: Callable[[], Awaitable[None]] | None = None
    ) -> None:
        """Stop the lag sampler, run ``on_loop_shutdown``, and join the thread."""
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            loop = self._loop

        if loop is None or not self._thread.is_alive():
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
                        "Admission lease I/O resource cleanup did not finish cleanly",
                        thread_name=self._name,
                        error=str(exc),
                    )
            else:
                shutdown_coro.close()
        except RuntimeError:
            shutdown_coro.close()

        try:
            if not loop.is_closed():
                loop.call_soon_threadsafe(loop.stop)
        except RuntimeError:
            pass

        await asyncio.to_thread(self._thread.join, SHUTDOWN_TIMEOUT_SECONDS)
        if self._thread.is_alive():
            logger.warning(
                "Admission lease I/O thread did not exit within shutdown timeout",
                thread_name=self._name,
                timeout_seconds=SHUTDOWN_TIMEOUT_SECONDS,
            )
