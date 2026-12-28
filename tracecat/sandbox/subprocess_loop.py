"""Opt-in background standard-asyncio thread for executor subprocesses.

``uvloop`` spawns subprocesses with ``fork()`` while holding the GIL, which
copies the parent process's page tables on the event-loop thread and stalls the
executor loop proportionally to RSS. The executor worker explicitly starts a
single background ``BackgroundLoopThread`` running CPython's stock
``SelectorEventLoop`` (which uses ``vfork()`` with the GIL released on Linux)
and stops it on shutdown.

Processes that do not opt in via ``start_subprocess_loop()`` (for example, the
agent executor worker, API, CLI, tests, or forked children) run directly on the
caller's current event loop, preserving existing behavior even when a global
``uvloop.EventLoopPolicy`` is installed.
"""

from __future__ import annotations

import asyncio
import os
import signal
import warnings
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import suppress
from typing import Any, Final

from tracecat.admission.io_thread import BackgroundLoopThread
from tracecat.concurrency import drain_future_through_cancellation
from tracecat.sandbox.utils import (
    finish_process_group_cleanup,
    terminate_process_group,
)

SUBPROCESS_LOOP_THREAD_NAME: Final = "executor-subprocess"

_subprocess_loop: BackgroundLoopThread | None = None
_previous_child_watcher: asyncio.AbstractChildWatcher | None = None


def _build_fallback_pidfd_watcher() -> asyncio.AbstractChildWatcher:
    """Create a PidfdChildWatcher that falls back to waitpid on EMFILE.

    In CPython 3.12, ``_UnixSelectorEventLoop._make_subprocess_transport`` calls
    ``watcher.add_child_handler()`` after ``Popen`` has already spawned the
    child and scheduled ``_connect_pipes``. If ``os.pidfd_open()`` fails with
    ``EMFILE`` there, CPython propagates the error while the transport's
    pipe-connect task still holds a strong reference to it, leaving the child
    running (and later a zombie) while the caller unwinds. Falling back to
    ``ThreadedChildWatcher`` (which needs no file descriptor) keeps the child
    tracked and reaped cleanly; if even thread creation fails, the child is
    killed and reaped immediately before the error propagates.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)

        class _FallbackPidfdChildWatcher(asyncio.PidfdChildWatcher):
            def __init__(self) -> None:
                super().__init__()
                self._fallback = asyncio.ThreadedChildWatcher()

            def add_child_handler(
                self,
                pid: int,
                callback: Callable[..., object],
                *args: object,
            ) -> None:
                try:
                    super().add_child_handler(pid, callback, *args)
                except OSError:
                    try:
                        self._fallback.add_child_handler(pid, callback, *args)
                    except BaseException:
                        # All callers spawn with start_new_session=True (pid == pgid),
                        # so killpg terminates descendants before reaping the leader.
                        with suppress(ProcessLookupError):
                            os.killpg(pid, signal.SIGKILL)
                        with suppress(ProcessLookupError):
                            os.kill(pid, signal.SIGKILL)
                        with suppress(ChildProcessError):
                            os.waitpid(pid, 0)
                        raise

            def close(self) -> None:
                self._fallback.close()
                super().close()

        return _FallbackPidfdChildWatcher()


def _install_safe_pidfd_watcher() -> None:
    """Wrap stock ``PidfdChildWatcher`` with EMFILE fallback when active."""
    global _previous_child_watcher
    if not (
        hasattr(asyncio, "PidfdChildWatcher")
        and hasattr(asyncio, "ThreadedChildWatcher")
    ):
        return
    policy = asyncio.get_event_loop_policy()
    if not (
        hasattr(policy, "get_child_watcher") and hasattr(policy, "set_child_watcher")
    ):
        return
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            current = policy.get_child_watcher()
    except (AttributeError, NotImplementedError):
        return
    if type(current) is asyncio.PidfdChildWatcher:
        _previous_child_watcher = current
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            policy.set_child_watcher(_build_fallback_pidfd_watcher())


def _restore_child_watcher() -> None:
    """Restore any stock ``PidfdChildWatcher`` wrapped by ``start_subprocess_loop``."""
    global _previous_child_watcher
    previous = _previous_child_watcher
    _previous_child_watcher = None
    if previous is None:
        return
    policy = asyncio.get_event_loop_policy()
    if not hasattr(policy, "set_child_watcher"):
        return
    with suppress(AttributeError, NotImplementedError):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            policy.set_child_watcher(previous)


def get_subprocess_loop_thread() -> BackgroundLoopThread | None:
    """Return the active background subprocess thread for this PID, or ``None``."""
    thread = _subprocess_loop
    if (
        thread is not None
        and thread.pid == os.getpid()
        and not thread.closed
        and thread.is_alive()
    ):
        return thread
    return None


def start_subprocess_loop() -> BackgroundLoopThread:
    """Start the process-wide background subprocess thread (idempotent)."""
    global _subprocess_loop
    if (existing := get_subprocess_loop_thread()) is not None:
        return existing
    _install_safe_pidfd_watcher()
    started = BackgroundLoopThread(
        name=SUBPROCESS_LOOP_THREAD_NAME,
        loop_factory=asyncio.SelectorEventLoop,
        enable_loop_lag=False,
    )
    started.start()
    _subprocess_loop = started
    return started


async def run_on_subprocess_loop[T](
    coro_factory: Callable[[], Coroutine[Any, Any, T]],
) -> T:
    """Run ``coro_factory()`` on the subprocess thread if started, else inline."""
    thread = get_subprocess_loop_thread()
    if thread is None:
        return await coro_factory()
    return await thread.run(coro_factory, wait_on_cancel=True)


async def spawn_rejoin_on_cancel(
    spawn: Callable[[], Coroutine[Any, Any, asyncio.subprocess.Process]],
    *,
    terminate: Callable[
        [asyncio.subprocess.Process], Awaitable[None]
    ] = terminate_process_group,
) -> asyncio.subprocess.Process:
    """Await a subprocess spawn without abandoning a child that finishes after cancel.

    If the caller is cancelled while ``spawn()`` is mid-flight, finishes
    connecting pipes so stock ``SelectorEventLoop`` returns the ``Process``,
    drains captured pipes concurrently with process-group termination via
    ``finish_process_group_cleanup``, and then propagates ``CancelledError``.
    """
    spawn_task = asyncio.create_task(spawn())
    try:
        return await asyncio.shield(spawn_task)
    except asyncio.CancelledError as cancel_error:
        spawn_error = await drain_future_through_cancellation(spawn_task)
        if spawn_error is not None:
            if isinstance(spawn_error, asyncio.CancelledError):
                raise cancel_error from None
            raise cancel_error from spawn_error
        process = spawn_task.result()
        # Drain captured pipes concurrently with termination via the same
        # cleanup path as communicate_process_group so full stdout/stderr
        # buffers cannot deadlock process.wait() on the stock transport.
        communicate_task = asyncio.create_task(process.communicate())
        cleanup_error = await drain_future_through_cancellation(
            asyncio.create_task(
                finish_process_group_cleanup(
                    process,
                    communicate_task,
                    None,
                    terminate,
                )
            )
        )
        if cleanup_error is not None:
            raise cancel_error from cleanup_error
        raise cancel_error


async def shutdown_subprocess_loop() -> None:
    """Drain in-flight subprocesses and stop the process-wide subprocess thread."""
    global _subprocess_loop
    thread = _subprocess_loop
    _subprocess_loop = None
    try:
        if thread is not None:
            await thread.aclose(drain=True)
    finally:
        _restore_child_watcher()


def _reset_subprocess_loop_after_fork() -> None:
    """Ensure a forked child sees the subprocess loop as not started."""
    global _subprocess_loop, _previous_child_watcher
    _subprocess_loop = None
    _previous_child_watcher = None


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_subprocess_loop_after_fork)
