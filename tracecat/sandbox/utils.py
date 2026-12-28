"""Shared sandbox utilities.

Provides common utilities used by both Python script sandbox (tracecat/sandbox/)
and agent runtime sandbox (tracecat/agent/sandbox/).
"""

from __future__ import annotations

import asyncio
import os
import shutil
import signal
import subprocess
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path

from tracecat.concurrency import rejoin_future_through_cancellation
from tracecat.logger import logger

_PID_NAMESPACE_AVAILABLE: bool | None = None
_PID_NAMESPACE_PROBE_ERROR: str | None = None
_PROCESS_EXIT_FAST_POLL_INTERVAL_SECONDS = 0.001
_PROCESS_EXIT_FAST_POLL_WINDOW_SECONDS = 0.1
_PROCESS_EXIT_POLL_INTERVAL_SECONDS = 0.01


def _kill_direct_children(parent_pid: int) -> None:
    """SIGKILL direct non-zombie children of ``parent_pid`` via pidfd on Linux."""
    pidfd_open = getattr(os, "pidfd_open", None)  # Linux-only stdlib syscall
    pidfd_send = getattr(signal, "pidfd_send_signal", None)  # Linux-only stdlib syscall
    if pidfd_open is None or pidfd_send is None:
        return
    try:
        task_entries = list(Path(f"/proc/{parent_pid}/task").iterdir())
    except OSError:
        return
    child_pids: set[int] = set()
    for entry in task_entries:
        with suppress(OSError):
            child_pids.update(
                int(t) for t in (entry / "children").read_bytes().split() if t.isdigit()
            )
    parent_bytes = str(parent_pid).encode("ascii")
    for child_pid in child_pids:
        try:
            pidfd = pidfd_open(child_pid, 0)
        except OSError:
            continue
        try:
            with suppress(OSError):
                fields = dict(
                    line.split(b":", 1)
                    for line in Path(f"/proc/{child_pid}/status")
                    .read_bytes()
                    .split(b"\n")
                    if b":" in line
                )
                if fields.get(b"PPid", b"").strip() == parent_bytes and not fields.get(
                    b"State", b""
                ).lstrip().startswith(b"Z"):
                    pidfd_send(pidfd, signal.SIGKILL)
        finally:
            os.close(pidfd)


async def _wait_for_exit(
    process: asyncio.subprocess.Process,
    timeout: float,
    *,
    on_poll: Callable[[], None] | None = None,
) -> bool:
    """Poll ``process.returncode`` until exit or ``timeout``, running ``on_poll``."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    fast_deadline = loop.time() + _PROCESS_EXIT_FAST_POLL_WINDOW_SECONDS
    while process.returncode is None:
        if on_poll is not None:
            on_poll()
        remaining = deadline - loop.time()
        if remaining <= 0:
            return False
        interval = (
            _PROCESS_EXIT_FAST_POLL_INTERVAL_SECONDS
            if loop.time() < fast_deadline
            else _PROCESS_EXIT_POLL_INTERVAL_SECONDS
        )
        await asyncio.sleep(min(interval, remaining))
    return True


async def terminate_process_group(
    process: asyncio.subprocess.Process,
    *,
    grace_seconds: float = 0.0,
) -> None:
    """Kill and reap a subprocess session, including any surviving descendants.

    The subprocess must have been started with ``start_new_session=True``, which
    makes its PID the process-group ID. Calling this after normal completion is
    intentional: a subprocess can exit while leaving background descendants
    alive. When ``grace_seconds > 0`` and the leader is still running, sends
    ``SIGTERM`` to the leader and ``SIGKILL``s direct children via pidfd on
    every poll so jailed workloads stop immediately while ``nsjail`` reaps them.
    """
    if grace_seconds > 0 and process.returncode is None:
        try:
            os.kill(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        else:
            if not await _wait_for_exit(
                process,
                grace_seconds,
                on_poll=lambda: _kill_direct_children(process.pid),
            ):
                logger.warning(
                    "Process did not exit after SIGTERM; falling back to SIGKILL",
                    pid=process.pid,
                    grace_seconds=grace_seconds,
                )
                if process.returncode is None:
                    _kill_direct_children(process.pid)
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    if process.returncode is None:
        with suppress(ProcessLookupError):
            process.kill()
    await process.wait()


async def terminate_supervised_process(process: asyncio.subprocess.Process) -> None:
    """Request descendant cleanup from a Linux process supervisor."""
    if process.returncode is None:
        with suppress(ProcessLookupError):
            os.kill(process.pid, signal.SIGTERM)
        # An untrusted action runs under the supervisor's UID and can stop the
        # outer supervisor. SIGTERM remains pending for a stopped process, so
        # resume it before waiting for its cleanup handler to run.
        with suppress(ProcessLookupError):
            os.kill(process.pid, signal.SIGCONT)
    # The supervisor exits only after its detached subreaper has killed and
    # reaped the action's complete descendant tree. Do not impose a shorter
    # wait that could release registry leases while cleanup is still active.
    await process.wait()


async def finish_process_group_cleanup(
    process: asyncio.subprocess.Process,
    communicate_task: asyncio.Task[tuple[bytes | None, bytes | None]],
    termination_task: asyncio.Future[None] | None,
    terminate: Callable[[asyncio.subprocess.Process], Awaitable[None]],
) -> None:
    """Finish process termination and consume the communication task."""
    if termination_task is None:
        termination_task = asyncio.ensure_future(terminate(process))
    try:
        await termination_task
    finally:
        if not communicate_task.done():
            communicate_task.cancel()
        with suppress(asyncio.CancelledError):
            await communicate_task


async def communicate_process_group(
    process: asyncio.subprocess.Process,
    *,
    input: bytes | None = None,  # noqa: A002
    timeout: float | None = None,
    terminate: Callable[[asyncio.subprocess.Process], Awaitable[None]] | None = None,
) -> tuple[bytes, bytes]:
    """Communicate with a process while containing its process group.

    A background descendant can inherit the leader's output pipes, causing both
    ``communicate()`` and asyncio's ``wait()`` to wait after the leader exits.
    Polling ``returncode`` observes the leader exit independently, letting us
    terminate the group immediately and close those pipes. Polling uses a 1 ms
    interval for the first 100 ms so fast subprocesses return promptly, then
    backs off to 10 ms. Cancellation also terminates the group before it
    propagates. Callers with a stronger process supervisor can supply its
    cleanup function as ``terminate``.
    """
    terminator = terminate or terminate_process_group
    communicate_task = asyncio.create_task(process.communicate(input=input))
    termination_task: asyncio.Future[None] | None = None
    operation_error: BaseException | None = None
    try:
        async with asyncio.timeout(timeout):
            loop = asyncio.get_running_loop()
            fast_deadline = loop.time() + _PROCESS_EXIT_FAST_POLL_WINDOW_SECONDS
            while process.returncode is None:
                await asyncio.sleep(
                    _PROCESS_EXIT_FAST_POLL_INTERVAL_SECONDS
                    if loop.time() < fast_deadline
                    else _PROCESS_EXIT_POLL_INTERVAL_SECONDS
                )
            termination_task = asyncio.ensure_future(terminator(process))
            await asyncio.shield(termination_task)
            stdout, stderr = await communicate_task
    except BaseException as e:
        operation_error = e
        raise
    finally:
        cleanup_task = asyncio.create_task(
            finish_process_group_cleanup(
                process,
                communicate_task,
                termination_task,
                terminator,
            )
        )
        try:
            await rejoin_future_through_cancellation(cleanup_task)
        except BaseException as cleanup_error:
            if operation_error is not None:
                raise operation_error from cleanup_error
            raise

    if stdout is None or stderr is None:
        raise RuntimeError("Captured stdout and stderr are required")
    return stdout, stderr


async def pid_namespace_available() -> bool:
    """Check whether ``unshare --pid --fork --kill-child`` works on this host.

    The result and any failure reason are cached for the process lifetime.
    """
    global _PID_NAMESPACE_AVAILABLE, _PID_NAMESPACE_PROBE_ERROR
    if _PID_NAMESPACE_AVAILABLE is not None:
        return _PID_NAMESPACE_AVAILABLE

    if shutil.which("unshare") is None:
        _PID_NAMESPACE_PROBE_ERROR = "unshare binary not found"
        _PID_NAMESPACE_AVAILABLE = False
        return False

    probe: asyncio.subprocess.Process | None = None
    try:
        probe = await asyncio.create_subprocess_exec(
            "unshare",
            "--pid",
            "--fork",
            "--kill-child",
            "true",
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        await asyncio.wait_for(probe.wait(), timeout=2)
        _PID_NAMESPACE_AVAILABLE = probe.returncode == 0
        _PID_NAMESPACE_PROBE_ERROR = (
            None
            if _PID_NAMESPACE_AVAILABLE
            else f"unshare probe exited with status {probe.returncode}"
        )
    except TimeoutError:
        if probe is not None:
            with suppress(ProcessLookupError):
                probe.kill()
            await probe.wait()
        _PID_NAMESPACE_PROBE_ERROR = "unshare probe timed out"
        _PID_NAMESPACE_AVAILABLE = False
    except Exception as e:
        if probe is not None:
            with suppress(ProcessLookupError):
                probe.kill()
            await probe.wait()
        _PID_NAMESPACE_PROBE_ERROR = f"unshare probe failed: {e}"
        _PID_NAMESPACE_AVAILABLE = False
    return _PID_NAMESPACE_AVAILABLE


def pid_namespace_probe_error() -> str | None:
    """Return the cached PID namespace probe failure reason, if any."""
    return _PID_NAMESPACE_PROBE_ERROR
