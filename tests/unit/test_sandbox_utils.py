"""Unit tests for process-group containment and adaptive exit polling in sandbox utils."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import sys
import time
from collections.abc import AsyncIterator, Coroutine
from pathlib import Path
from typing import Any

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
    """Isolation gate B4: leader exit kills stdout-holding grandchildren immediately."""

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
def test_communicate_process_group_timeout_and_cancellation_kill_group(
    tmp_path: Path,
    loop_kind: str,
) -> None:
    """Timeout and cancellation both tear down the leader and its grandchildren."""

    async def scenario() -> None:
        timeout_dir = tmp_path / "timeout"
        timeout_dir.mkdir()
        async with _spawn_leader_with_grandchild(timeout_dir, leader_sleep=30.0) as (
            proc,
            pid_file,
        ):
            grandchild_pid = await _read_pid_file(pid_file)
            assert _process_is_running(grandchild_pid)
            with pytest.raises(TimeoutError):
                await communicate_process_group(proc, timeout=0.05)
            assert proc.returncode is not None
            assert await _wait_until_dead(grandchild_pid)

        cancel_dir = tmp_path / "cancel"
        cancel_dir.mkdir()
        async with _spawn_leader_with_grandchild(cancel_dir, leader_sleep=30.0) as (
            proc,
            pid_file,
        ):
            grandchild_pid = await _read_pid_file(pid_file)
            assert _process_is_running(grandchild_pid)
            task = asyncio.create_task(communicate_process_group(proc, timeout=30.0))
            await asyncio.sleep(0.02)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert proc.returncode is not None
            assert await _wait_until_dead(grandchild_pid)

    _run_on_loop(loop_kind, scenario())


def test_communicate_process_group_uses_adaptive_poll_intervals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fast 1 ms polling runs for the first 100 ms, then backs off to 10 ms."""
    real_sleep = asyncio.sleep
    recorded: list[float] = []

    async def spy_sleep(delay: float) -> None:
        recorded.append(delay)
        await real_sleep(delay)

    monkeypatch.setattr(sandbox_utils.asyncio, "sleep", spy_sleep)
    monkeypatch.setattr(sandbox_utils, "_PROCESS_EXIT_FAST_POLL_WINDOW_SECONDS", 0.02)

    async def scenario() -> None:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import time; time.sleep(0.06); print('done')",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        stdout, stderr = await communicate_process_group(proc, timeout=5.0)
        assert stdout.strip() == b"done", stderr.decode()

    asyncio.run(scenario())
    assert sandbox_utils._PROCESS_EXIT_FAST_POLL_INTERVAL_SECONDS in recorded
    assert sandbox_utils._PROCESS_EXIT_POLL_INTERVAL_SECONDS in recorded
    assert recorded[0] == sandbox_utils._PROCESS_EXIT_FAST_POLL_INTERVAL_SECONDS
    assert recorded[-1] == sandbox_utils._PROCESS_EXIT_POLL_INTERVAL_SECONDS
