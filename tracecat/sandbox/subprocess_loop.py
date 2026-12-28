"""Dedicated background standard-asyncio thread for executor subprocesses.

``uvloop`` spawns subprocesses with ``fork()`` while holding the GIL, which
copies the parent process's page tables on the event-loop thread and stalls the
executor loop proportionally to RSS. Running per-action subprocesses on a
single background ``BackgroundLoopThread`` with CPython's stock
``SelectorEventLoop`` uses ``subprocess.Popen`` (``vfork()`` with the GIL
released on Linux) and keeps the main ``uvloop`` event loop responsive during
bursts.
"""

from __future__ import annotations

import asyncio
import os
import threading
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any, Final

from tracecat.admission.io_thread import BackgroundLoopThread
from tracecat.concurrency import (
    drain_future_through_cancellation,
    get_blocking_io_executor,
    run_blocking_rejoin_on_cancel,
)
from tracecat.sandbox.utils import (
    finish_process_group_cleanup,
    terminate_process_group,
)

SUBPROCESS_LOOP_THREAD_NAME: Final = "executor-subprocess"

_subprocess_loop_lock = threading.Lock()
_subprocess_loop: BackgroundLoopThread | None = None


def get_subprocess_loop_thread() -> BackgroundLoopThread:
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
    immediately terminates and reaps the process (and its process group) via
    ``terminate``, and then propagates ``CancelledError``.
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
    with _subprocess_loop_lock:
        thread = _subprocess_loop
        _subprocess_loop = None
    if thread is not None:
        await thread.aclose(drain=True)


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
