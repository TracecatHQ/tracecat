"""Dedicated background standard-asyncio thread for executor subprocesses.

``uvloop`` spawns subprocesses with ``fork()`` while holding the GIL, which
copies the parent process's page tables on the event-loop thread and stalls the
executor loop proportionally to RSS. Running per-action subprocesses on a
single background thread with CPython's standard ``SelectorEventLoop`` uses
``subprocess.Popen`` (``vfork()`` with the GIL released on Linux) and keeps the
main ``uvloop`` event loop responsive during bursts.

Because the executor installs ``uvloop.EventLoopPolicy()`` globally,
``asyncio.get_child_watcher()`` raises ``NotImplementedError``. The background
loop therefore owns its own child watcher (``PidfdChildWatcher`` on Linux,
``ThreadedChildWatcher`` elsewhere) instead of consulting the global policy.
"""

from __future__ import annotations

import asyncio
import asyncio.unix_events as unix_events
import concurrent.futures
import contextvars
import os
import signal
import threading
from collections.abc import Callable, Coroutine
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Final

from tracecat.concurrency import (
    get_blocking_io_executor,
    rejoin_future_through_cancellation,
    run_blocking_rejoin_on_cancel,
)
from tracecat.logger import logger

SUBPROCESS_LOOP_THREAD_NAME: Final = "executor-subprocess"
STARTUP_TIMEOUT_SECONDS: Final = 5.0
SHUTDOWN_TIMEOUT_SECONDS: Final = 5.0


@dataclass(frozen=True, slots=True)
class _CallSuccess[T]:
    """Successful outcome delivered from the subprocess loop to its caller."""

    value: T


@dataclass(frozen=True, slots=True)
class _CallFailure:
    """Failed outcome delivered from the subprocess loop to its caller."""

    error: BaseException


type _CallOutcome[T] = _CallSuccess[T] | _CallFailure


@dataclass(slots=True)
class _SubmissionState:
    """Shared cancellation state between caller and subprocess loop thread."""

    cancelled: bool = False
    task: asyncio.Task[None] | None = None


def _can_use_pidfd() -> bool:
    """Return whether Linux pidfd_open is usable under the current kernel/seccomp."""
    if not hasattr(os, "pidfd_open"):
        return False
    try:
        os.close(os.pidfd_open(os.getpid(), 0))
    except OSError:
        return False
    return True


class _IsolatedSelectorEventLoop(asyncio.SelectorEventLoop):
    """Standard SelectorEventLoop with its own policy-independent child watcher."""

    def __init__(self) -> None:
        super().__init__()
        if _can_use_pidfd():
            self._owned_watcher: unix_events.AbstractChildWatcher = (
                unix_events.PidfdChildWatcher()
            )
        else:
            self._owned_watcher = unix_events.ThreadedChildWatcher()

    async def _make_subprocess_transport(
        self,
        protocol: asyncio.BaseProtocol,
        args: object,
        shell: bool,
        stdin: object,
        stdout: object,
        stderr: object,
        bufsize: int,
        extra: object = None,
        **kwargs: object,
    ) -> asyncio.SubprocessTransport:
        waiter = self.create_future()
        transp = unix_events._UnixSubprocessTransport(  # ty: ignore[missing-attribute] -- CPython unix_events internal not exposed in typeshed
            self,
            protocol,
            args,
            shell,
            stdin,
            stdout,
            stderr,
            bufsize,
            waiter=waiter,
            extra=extra,
            **kwargs,
        )
        try:
            self._owned_watcher.add_child_handler(
                transp.get_pid(),
                self._child_watcher_callback,  # ty: ignore[missing-attribute] -- CPython _UnixSelectorEventLoop method not exposed in typeshed
                transp,
            )
        except BaseException:
            if kwargs.get("start_new_session"):
                with suppress(ProcessLookupError):
                    os.killpg(transp.get_pid(), signal.SIGKILL)
            with suppress(BaseException):
                await rejoin_future_through_cancellation(waiter)
            transp.close()
            if transp._proc is not None:
                transp._proc.wait()
            raise

        try:
            await asyncio.shield(waiter)
        except (SystemExit, KeyboardInterrupt):
            raise
        except BaseException:
            if kwargs.get("start_new_session"):
                with suppress(ProcessLookupError):
                    os.killpg(transp.get_pid(), signal.SIGKILL)
            # Let _connect_pipes finish wiring stdio pipes so transp.close()
            # closes every pipe transport (including stdin) and _wait() never
            # stalls waiting on an unclosed write pipe.
            with suppress(BaseException):
                await rejoin_future_through_cancellation(waiter)
            transp.close()
            await rejoin_future_through_cancellation(
                asyncio.ensure_future(transp._wait())
            )
            raise

        return transp

    def close(self) -> None:
        self._owned_watcher.close()
        super().close()


class SubprocessLoopThread:
    """Single background thread running a standard SelectorEventLoop for spawns."""

    def __init__(self, *, name: str = SUBPROCESS_LOOP_THREAD_NAME) -> None:
        self._name = name
        self._pid = os.getpid()
        self._loop: _IsolatedSelectorEventLoop | None = None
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
    def closed(self) -> bool:
        """Whether shutdown has been initiated or completed."""
        return self._closing or self._closed

    def is_alive(self) -> bool:
        """Whether the background thread is currently running."""
        return self._thread.is_alive()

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
                f"Subprocess asyncio thread {self._name!r} did not start in time"
            )
        if self._startup_error is not None:
            self._thread.join(timeout=1.0)
            raise RuntimeError(
                f"Subprocess asyncio thread {self._name!r} failed during startup"
            ) from self._startup_error

    def _on_loop_started(self) -> None:
        with self._state_lock:
            closed = self._closed
            loop = self._loop
        if closed:
            if loop is not None and not loop.is_closed():
                loop.stop()
            return
        self._started.set()

    def _run_loop(self) -> None:
        loop: _IsolatedSelectorEventLoop | None = None
        try:
            loop = _IsolatedSelectorEventLoop()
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
                "Subprocess asyncio thread crashed",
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
                            asyncio.gather(*pending, return_exceptions=True)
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

    def _request_cancel(
        self,
        state: _SubmissionState,
        loop: _IsolatedSelectorEventLoop,
    ) -> None:
        with self._state_lock:
            state.cancelled = True
            task = state.task
        if task is not None and not loop.is_closed():
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(task.cancel)

    async def run[T](self, coro_factory: Callable[[], Coroutine[Any, Any, T]]) -> T:
        """Run ``coro_factory()`` on this thread's standard asyncio loop.

        Preserves caller ``contextvars`` and waits for the background task's
        cleanup to finish before propagating caller ``CancelledError``.
        """
        if os.getpid() != self._pid:
            raise RuntimeError(
                f"Subprocess asyncio thread {self._name!r} cannot be used after fork"
            )

        loop = self._loop
        if loop is not None:
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None
            if running_loop is loop:
                return await coro_factory()

        ctx = contextvars.copy_context()
        with self._state_lock:
            if (
                self._closing
                or self._closed
                or self._loop is None
                or self._loop.is_closed()
            ):
                raise RuntimeError(
                    f"Subprocess asyncio thread {self._name!r} is closed"
                )
            loop = self._loop
            self._active_count += 1
            self._drained.clear()

        done_future: concurrent.futures.Future[_CallOutcome[T]] = (
            concurrent.futures.Future()
        )
        state = _SubmissionState()

        async def _runner() -> None:
            try:
                with self._state_lock:
                    already_cancelled = state.cancelled
                if already_cancelled:
                    done_future.set_result(_CallFailure(asyncio.CancelledError()))
                    return
                value = await coro_factory()
                done_future.set_result(_CallSuccess(value))
            except BaseException as exc:
                done_future.set_result(_CallFailure(exc))
            finally:
                self._finish_active()

        def _schedule_on_loop() -> None:
            with self._state_lock:
                already_cancelled = state.cancelled
            if already_cancelled:
                done_future.set_result(_CallFailure(asyncio.CancelledError()))
                self._finish_active()
                return
            try:
                task = loop.create_task(_runner(), context=ctx)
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

    async def aclose(self) -> None:
        """Stop accepting new work, wait for running operations, and join."""
        if os.getpid() != self._pid:
            return

        with self._state_lock:
            self._closing = True
            loop = self._loop
            thread = self._thread

        if loop is None or not thread.is_alive():
            with self._state_lock:
                self._closed = True
            return

        # Never stop the loop before in-flight subprocess operations finish.
        await asyncio.to_thread(self._drained.wait)

        with self._state_lock:
            self._closed = True

        if not loop.is_closed():
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(loop.stop)

        await asyncio.to_thread(thread.join, SHUTDOWN_TIMEOUT_SECONDS)
        if thread.is_alive():
            logger.warning(
                "Subprocess asyncio thread did not exit within shutdown timeout",
                thread_name=self._name,
                timeout_seconds=SHUTDOWN_TIMEOUT_SECONDS,
            )


_subprocess_loop_lock = threading.Lock()
_subprocess_loop: SubprocessLoopThread | None = None


def get_subprocess_loop_thread() -> SubprocessLoopThread:
    """Return the process-wide background subprocess thread, starting it lazily."""
    global _subprocess_loop
    current_pid = os.getpid()
    thread = _subprocess_loop
    if (
        thread is not None
        and thread.pid == current_pid
        and not thread.closed
        and thread.is_alive()
    ):
        return thread

    with _subprocess_loop_lock:
        thread = _subprocess_loop
        if (
            thread is not None
            and thread.pid == current_pid
            and not thread.closed
            and thread.is_alive()
        ):
            return thread
        started = SubprocessLoopThread()
        started.start()
        _subprocess_loop = started
        return started


async def run_on_subprocess_loop[T](
    coro_factory: Callable[[], Coroutine[Any, Any, T]],
) -> T:
    """Run ``coro_factory()`` on the executor's dedicated subprocess loop thread."""
    current_pid = os.getpid()
    thread = _subprocess_loop
    if (
        thread is None
        or thread.pid != current_pid
        or thread.closed
        or not thread.is_alive()
    ):
        thread = await run_blocking_rejoin_on_cancel(
            get_subprocess_loop_thread,
            executor=get_blocking_io_executor(),
        )
    return await thread.run(coro_factory)


async def shutdown_subprocess_loop() -> None:
    """Drain in-flight subprocesses and stop the process-wide subprocess thread."""
    global _subprocess_loop
    with _subprocess_loop_lock:
        thread = _subprocess_loop
        _subprocess_loop = None
    if thread is not None:
        await thread.aclose()


def _before_fork_subprocess_loop() -> None:
    _subprocess_loop_lock.acquire()


def _after_fork_parent_subprocess_loop() -> None:
    _subprocess_loop_lock.release()


def _reset_subprocess_loop_after_fork() -> None:
    """Discard any inherited subprocess thread in a forked child process.

    Background threads do not survive ``os.fork()``; dropping the stale
    reference and recreating the lock ensures a child never touches the
    parent's dead loop or lock.
    """
    global _subprocess_loop, _subprocess_loop_lock
    _subprocess_loop = None
    _subprocess_loop_lock = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(
        before=_before_fork_subprocess_loop,
        after_in_parent=_after_fork_parent_subprocess_loop,
        after_in_child=_reset_subprocess_loop_after_fork,
    )
