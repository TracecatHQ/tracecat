"""Unit tests for event-driven process-group containment in sandbox utils."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import sys
import time
from collections.abc import AsyncIterator, Coroutine
from pathlib import Path
from typing import Any, cast

import pytest
import uvloop

from tracecat.sandbox import utils as sandbox_utils
from tracecat.sandbox.utils import communicate_process_group


def _process_is_running(pid: int) -> bool:
    """Return whether a process is alive, treating Linux zombies as terminated."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    if not Path("/proc").is_dir():
        return True
    stat_path = Path(f"/proc/{pid}/stat")
    try:
        stat_text = stat_path.read_text()
    except (FileNotFoundError, ProcessLookupError):
        return False
    # Field 3 (after the comm field in parens) is the Linux process state.
    after_comm = stat_text.rsplit(")", 1)[-1].split()
    return not (after_comm and after_comm[0] == "Z")


async def _wait_until_dead(pid: int, *, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _process_is_running(pid):
            return True
        await asyncio.sleep(0.01)
    return not _process_is_running(pid)


async def _read_pid_file(pid_file: Path, *, timeout: float = 5.0) -> int:
    """Wait until an atomically published PID file is readable and return the PID."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pid_file.exists():
            text = pid_file.read_text().strip()
            if text:
                return int(text)
        await asyncio.sleep(0.01)
    raise AssertionError(f"Timed out waiting for non-empty PID file {pid_file}")


def _run_on_loop(loop_kind: str, coro: Coroutine[Any, Any, None]) -> None:
    if loop_kind == "uvloop":
        uvloop.run(coro)
    else:
        asyncio.run(coro)


def _assert_protocol_restored(proc: asyncio.subprocess.Process) -> None:
    protocol = getattr(proc, "_protocol", None)
    assert protocol is not None
    assert "process_exited" not in protocol.__dict__


@contextlib.asynccontextmanager
async def _spawn_leader_with_grandchild(
    tmp_path: Path,
    *,
    leader_output: str | None = None,
    leader_sleep: float = 0.0,
) -> AsyncIterator[tuple[asyncio.subprocess.Process, Path]]:
    """Spawn a session leader that launches a sleeping stdout-holding grandchild."""
    pid_file = tmp_path / "grandchild.pid"
    tmp_pid_file = tmp_path / "grandchild.pid.tmp"
    lines = [
        "import os, subprocess, sys, time",
        "from pathlib import Path",
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])",
        f"Path({str(tmp_pid_file)!r}).write_text(str(child.pid))",
        f"os.replace({str(tmp_pid_file)!r}, {str(pid_file)!r})",
    ]
    if leader_output is not None:
        lines.extend(
            [
                f"sys.stdout.write({leader_output!r})",
                "sys.stdout.flush()",
            ]
        )
    if leader_sleep > 0:
        lines.append(f"time.sleep({leader_sleep!r})")

    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "\n".join(lines),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        yield proc, pid_file
    finally:
        if pid_file.exists():
            with contextlib.suppress(ValueError, OSError):
                grandchild_pid = int(pid_file.read_text().strip())
                with contextlib.suppress(ProcessLookupError):
                    os.kill(grandchild_pid, signal.SIGKILL)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        if proc.returncode is None:
            await proc.wait()


@pytest.mark.parametrize("loop_kind", ["asyncio", "uvloop"])
def test_communicate_process_group_kills_grandchild_holding_stdout_on_leader_exit(
    tmp_path: Path,
    loop_kind: str,
) -> None:
    """Isolation gate B4: leader exit kills stdout-holding grandchildren immediately.

    A naive ``await process.wait()`` stalls on CPython's stdlib event loop when
    a background descendant inherits stdout. Observing the leader's exit event
    lets ``communicate_process_group`` tear down the whole process group as soon
    as the leader exits and still return the leader's captured output.
    """

    async def scenario() -> None:
        async with _spawn_leader_with_grandchild(
            tmp_path, leader_output="leader-done\n"
        ) as (proc, pid_file):
            started = time.perf_counter()
            stdout, stderr = await communicate_process_group(proc, timeout=5.0)
            elapsed = time.perf_counter() - started

            assert stdout == b"leader-done\n", stderr.decode()
            assert proc.returncode == 0
            assert elapsed < 3.0, f"expected prompt group teardown, took {elapsed:.2f}s"

            grandchild_pid = await _read_pid_file(pid_file)
            assert await _wait_until_dead(grandchild_pid), (
                f"grandchild {grandchild_pid} survived leader exit"
            )
            _assert_protocol_restored(proc)

    _run_on_loop(loop_kind, scenario())


@pytest.mark.parametrize("loop_kind", ["asyncio", "uvloop"])
def test_communicate_process_group_wakes_without_polling_sleep(
    monkeypatch: pytest.MonkeyPatch,
    loop_kind: str,
) -> None:
    """Real subprocesses wake via SubprocessProtocol.process_exited without polling."""

    async def fail_on_poll(_delay: float) -> None:
        raise AssertionError(
            "communicate_process_group must not poll with asyncio.sleep"
        )

    monkeypatch.setattr(sandbox_utils.asyncio, "sleep", fail_on_poll)

    async def scenario() -> None:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "print('event-driven')",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        stdout, stderr = await communicate_process_group(proc, timeout=5.0)
        assert stdout.strip() == b"event-driven", stderr.decode()
        assert proc.returncode == 0

    _run_on_loop(loop_kind, scenario())


@pytest.mark.parametrize("loop_kind", ["asyncio", "uvloop"])
def test_communicate_process_group_handles_already_exited_leader_with_grandchild(
    tmp_path: Path,
    loop_kind: str,
) -> None:
    """If the leader already exited before communicate_process_group starts, still kill descendants."""

    async def scenario() -> None:
        async with _spawn_leader_with_grandchild(
            tmp_path, leader_output="already-done\n"
        ) as (proc, pid_file):
            deadline = time.monotonic() + 5.0
            while proc.returncode is None and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert proc.returncode == 0

            stdout, stderr = await communicate_process_group(proc, timeout=5.0)
            assert stdout == b"already-done\n", stderr.decode()
            grandchild_pid = await _read_pid_file(pid_file)
            assert await _wait_until_dead(grandchild_pid)

    _run_on_loop(loop_kind, scenario())


@pytest.mark.parametrize("loop_kind", ["asyncio", "uvloop"])
def test_communicate_process_group_timeout_kills_group_and_restores_protocol(
    tmp_path: Path,
    loop_kind: str,
) -> None:
    """Timeout tears down leader and descendants and leaves no hooked callback behind."""

    async def scenario() -> None:
        async with _spawn_leader_with_grandchild(tmp_path, leader_sleep=30.0) as (
            proc,
            pid_file,
        ):
            grandchild_pid = await _read_pid_file(pid_file)

            with pytest.raises(TimeoutError):
                await communicate_process_group(proc, timeout=0.05)

            assert proc.returncode is not None
            assert await _wait_until_dead(grandchild_pid)
            _assert_protocol_restored(proc)

    _run_on_loop(loop_kind, scenario())


@pytest.mark.parametrize("loop_kind", ["asyncio", "uvloop"])
def test_communicate_process_group_cancellation_kills_group_and_restores_protocol(
    tmp_path: Path,
    loop_kind: str,
) -> None:
    """Task cancellation tears down leader and descendants and restores protocol."""

    async def scenario() -> None:
        async with _spawn_leader_with_grandchild(tmp_path, leader_sleep=30.0) as (
            proc,
            pid_file,
        ):
            grandchild_pid = await _read_pid_file(pid_file)
            protocol = getattr(proc, "_protocol", None)
            assert protocol is not None

            task = asyncio.create_task(communicate_process_group(proc, timeout=30.0))
            deadline = time.monotonic() + 2.0
            while "process_exited" not in protocol.__dict__ and (
                time.monotonic() < deadline
            ):
                await asyncio.sleep(0.005)
            assert "process_exited" in protocol.__dict__

            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

            assert proc.returncode is not None
            assert await _wait_until_dead(grandchild_pid)
            _assert_protocol_restored(proc)

    _run_on_loop(loop_kind, scenario())


@pytest.mark.parametrize("loop_kind", ["asyncio", "uvloop"])
def test_communicate_process_group_preserves_existing_instance_process_exited(
    loop_kind: str,
) -> None:
    """If the protocol already had an instance-level process_exited callback, restore it."""

    async def scenario() -> None:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "print('custom-cb')",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        protocol = getattr(proc, "_protocol", None)
        assert isinstance(protocol, asyncio.SubprocessProtocol)
        original = protocol.process_exited
        called: list[bool] = []

        def custom_exited() -> None:
            called.append(True)
            original()

        protocol.process_exited = custom_exited
        stdout, stderr = await communicate_process_group(proc, timeout=5.0)
        assert stdout.strip() == b"custom-cb", stderr.decode()
        assert called == [True]
        assert protocol.process_exited is custom_exited

    _run_on_loop(loop_kind, scenario())


def test_wait_for_process_exit_falls_back_to_polling_for_slotted_and_mock_protocols() -> (
    None
):
    """Non-standard / slotted protocols cleanly fall back to polling returncode."""

    class _SlottedProtocol(asyncio.SubprocessProtocol):
        __slots__ = ()

    class _FakeProcess:
        def __init__(self, protocol: object | None) -> None:
            self.returncode: int | None = None
            if protocol is not None:
                self._protocol = protocol

    async def scenario(protocol: object | None) -> None:
        proc = _FakeProcess(protocol)

        async def finish_soon() -> None:
            await asyncio.sleep(0.02)
            proc.returncode = 0

        finisher = asyncio.create_task(finish_soon())
        try:
            await asyncio.wait_for(
                sandbox_utils._wait_for_process_exit(
                    cast(asyncio.subprocess.Process, proc)
                ),
                timeout=2.0,
            )
            assert proc.returncode == 0
        finally:
            await finisher

    asyncio.run(scenario(None))
    asyncio.run(scenario(_SlottedProtocol()))
