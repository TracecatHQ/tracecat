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

from tracecat.concurrency import rejoin_future_through_cancellation

_PID_NAMESPACE_AVAILABLE: bool | None = None
_PID_NAMESPACE_PROBE_ERROR: str | None = None
_PROCESS_EXIT_POLL_INTERVAL_SECONDS = 0.01


async def terminate_process_group(process: asyncio.subprocess.Process) -> None:
    """Kill and reap a subprocess session, including any surviving descendants.

    The subprocess must have been started with ``start_new_session=True``, which
    makes its PID the process-group ID. Calling this after normal completion is
    intentional: a subprocess can exit while leaving background descendants
    alive.
    """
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


async def _finish_process_group_cleanup(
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


async def _wait_for_process_exit(process: asyncio.subprocess.Process) -> None:
    """Wait for leader exit without waiting on inherited stdout/stderr pipes.

    ``asyncio.subprocess.Process.wait()`` on CPython's stdlib event loop does
    not resolve until every subprocess pipe reaches EOF, so a background
    descendant holding stdout or stderr open would stall ``process.wait()``
    indefinitely. Observing ``protocol.process_exited()`` wakes immediately on
    ``SIGCHLD`` on both CPython ``asyncio`` and ``uvloop``, letting the caller
    terminate the process group right away. Falls back to polling ``returncode``
    for mock/non-standard process objects that lack a ``SubprocessProtocol``.
    """
    if process.returncode is not None:
        return

    # asyncio.subprocess.Process exposes no public leader-only exit awaitable;
    # its internal _protocol receives process_exited() immediately on SIGCHLD.
    # Require an instance __dict__ so slotted custom protocols fall back to polling.
    protocol = getattr(process, "_protocol", None)
    protocol_dict = getattr(protocol, "__dict__", None)
    if isinstance(protocol, asyncio.SubprocessProtocol) and isinstance(
        protocol_dict, dict
    ):
        exited = asyncio.Event()
        had_instance_attr = "process_exited" in protocol_dict
        original_process_exited = protocol.process_exited

        def _on_process_exited() -> None:
            exited.set()
            original_process_exited()

        # Patch the instance callback temporarily to wake on SIGCHLD without
        # mutating the protocol class or leaving a reference cycle behind.
        protocol.process_exited = _on_process_exited
        try:
            if process.returncode is not None:
                return
            await exited.wait()
            return
        finally:
            if protocol.process_exited is _on_process_exited:
                if had_instance_attr:
                    protocol.process_exited = original_process_exited
                else:
                    delattr(protocol, "process_exited")

    while process.returncode is None:
        await asyncio.sleep(_PROCESS_EXIT_POLL_INTERVAL_SECONDS)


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
    Observing the leader's exit event directly lets us terminate the group
    immediately and close those pipes without polling. Cancellation also
    terminates the group before it propagates. Callers with a stronger process
    supervisor can supply its cleanup function as ``terminate``.
    """
    terminator = terminate or terminate_process_group
    communicate_task = asyncio.create_task(process.communicate(input=input))
    termination_task: asyncio.Future[None] | None = None
    operation_error: BaseException | None = None
    try:
        async with asyncio.timeout(timeout):
            await _wait_for_process_exit(process)
            termination_task = asyncio.ensure_future(terminator(process))
            await asyncio.shield(termination_task)
            stdout, stderr = await communicate_task
    except BaseException as e:
        operation_error = e
        raise
    finally:
        cleanup_task = asyncio.create_task(
            _finish_process_group_cleanup(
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
