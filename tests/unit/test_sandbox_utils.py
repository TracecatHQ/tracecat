"""Unit tests for process-group containment in sandbox utils."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Coroutine
from pathlib import Path
from typing import Any

import pytest
import uvloop

from tracecat.sandbox import utils as sandbox_utils
from tracecat.sandbox.utils import (
    communicate_process_group,
    terminate_process_group,
)


def _process_is_running(pid: int) -> bool:
    """Return whether a process is alive, treating Linux zombies as terminated."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    if not Path("/proc").is_dir():
        return True
    try:
        stat_bytes = Path(f"/proc/{pid}/stat").read_bytes()
    except (FileNotFoundError, ProcessLookupError):
        return False
    after_comm = stat_bytes.rsplit(b")", 1)[-1].split()
    return not (after_comm and after_comm[0] == b"Z")


async def _wait_until_dead(pid: int, *, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _process_is_running(pid):
            return True
        await asyncio.sleep(0.01)
    return not _process_is_running(pid)


async def _read_pid_file(pid_file: Path, *, timeout: float = 5.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pid_file.exists() and (text := pid_file.read_text().strip()):
            return int(text)
        await asyncio.sleep(0.01)
    raise AssertionError(f"Timed out waiting for non-empty PID file {pid_file}")


def _run_on_loop(loop_kind: str, coro: Coroutine[Any, Any, None]) -> None:
    uvloop.run(coro) if loop_kind == "uvloop" else asyncio.run(coro)


@contextlib.asynccontextmanager
async def _spawn_leader_with_grandchild(
    work_dir: Path,
    *,
    leader_output: str | None = None,
    leader_sleep: float = 0.0,
) -> AsyncIterator[tuple[asyncio.subprocess.Process, Path]]:
    """Spawn a session leader that launches a sleeping stdout-holding grandchild."""
    pid_file = work_dir / "grandchild.pid"
    tmp_pid_file = work_dir / "grandchild.pid.tmp"
    lines = [
        "import os, subprocess, sys, time",
        "from pathlib import Path",
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])",
        f"Path({str(tmp_pid_file)!r}).write_text(str(child.pid))",
        f"os.replace({str(tmp_pid_file)!r}, {str(pid_file)!r})",
    ]
    if leader_output is not None:
        lines.extend([f"sys.stdout.write({leader_output!r})", "sys.stdout.flush()"])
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
            with contextlib.suppress(ValueError, OSError, ProcessLookupError):
                os.kill(int(pid_file.read_text().strip()), signal.SIGKILL)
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
            assert await _wait_until_dead(grandchild_pid)

    _run_on_loop(loop_kind, scenario())


@pytest.mark.parametrize("loop_kind", ["asyncio", "uvloop"])
@pytest.mark.parametrize("mode", ["timeout", "cancel"])
def test_communicate_process_group_aborted_run_kills_group(
    tmp_path: Path,
    loop_kind: str,
    mode: str,
) -> None:
    """Timeout and cancellation both tear down the leader and its grandchildren."""

    async def scenario() -> None:
        async with _spawn_leader_with_grandchild(tmp_path, leader_sleep=30.0) as (
            proc,
            pid_file,
        ):
            grandchild_pid = await _read_pid_file(pid_file)
            assert _process_is_running(grandchild_pid)
            if mode == "timeout":
                with pytest.raises(TimeoutError):
                    await communicate_process_group(proc, timeout=0.05)
            else:
                task = asyncio.create_task(
                    communicate_process_group(proc, timeout=30.0)
                )
                await asyncio.sleep(0.02)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert proc.returncode is not None
            assert await _wait_until_dead(grandchild_pid)

    _run_on_loop(loop_kind, scenario())


@pytest.mark.parametrize("loop_kind", ["asyncio", "uvloop"])
def test_communicate_process_group_handles_already_exited_leader_with_grandchild(
    tmp_path: Path,
    loop_kind: str,
) -> None:
    """If the leader exits before communicate_process_group starts, still kill descendants."""

    async def scenario() -> None:
        async with _spawn_leader_with_grandchild(
            tmp_path, leader_output="already-done\n"
        ) as (proc, pid_file):
            deadline = time.monotonic() + 5.0
            while proc.returncode is None and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert proc.returncode == 0
            grandchild_pid = await _read_pid_file(pid_file)
            assert _process_is_running(grandchild_pid)

            stdout, stderr = await communicate_process_group(proc, timeout=5.0)
            assert stdout == b"already-done\n", stderr.decode()
            assert await _wait_until_dead(grandchild_pid)

    _run_on_loop(loop_kind, scenario())


def test_communicate_process_group_uses_adaptive_poll_intervals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exit polling uses 1 ms for the fast window, then backs off to 10 ms."""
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
    assert recorded[0] == sandbox_utils._PROCESS_EXIT_FAST_POLL_INTERVAL_SECONDS
    assert recorded[-1] == sandbox_utils._PROCESS_EXIT_POLL_INTERVAL_SECONDS


@pytest.mark.parametrize("loop_kind", ["asyncio", "uvloop"])
def test_terminate_process_group_sigterm_allows_supervisor_to_reap_out_of_group_child(
    tmp_path: Path,
    loop_kind: str,
) -> None:
    """SIGTERM grace lets a supervisor kill and reap a child in another session."""
    child_pid_file = tmp_path / "child.pid"
    child_pid_tmp = tmp_path / "child.pid.tmp"
    reaped_marker = tmp_path / "reaped"

    supervisor_script = "\n".join(
        [
            "import os, signal, subprocess, sys, time",
            "from pathlib import Path",
            "child = subprocess.Popen(",
            "    [sys.executable, '-c', 'import time; time.sleep(30)'],",
            "    start_new_session=True,",
            ")",
            "def on_sigterm(_signum, _frame):",
            "    try:",
            "        os.kill(child.pid, signal.SIGKILL)",
            "    except ProcessLookupError:",
            "        pass",
            "    child.wait()",
            f"    Path({str(reaped_marker)!r}).write_text('reaped')",
            "    os._exit(137)",
            "signal.signal(signal.SIGTERM, on_sigterm)",
            f"Path({str(child_pid_tmp)!r}).write_text(str(child.pid))",
            f"os.replace({str(child_pid_tmp)!r}, {str(child_pid_file)!r})",
            "while True:",
            "    time.sleep(1)",
        ]
    )

    async def scenario() -> None:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            supervisor_script,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        child_pid: int | None = None
        try:
            child_pid = await _read_pid_file(child_pid_file)
            assert _process_is_running(child_pid)

            await terminate_process_group(proc, grace_seconds=2.0)

            assert proc.returncode == 137
            assert reaped_marker.exists()
            assert await _wait_until_dead(child_pid)
        finally:
            if child_pid is not None:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(child_pid, signal.SIGKILL)
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            if proc.returncode is None:
                await proc.wait()

    _run_on_loop(loop_kind, scenario())


@pytest.mark.parametrize("loop_kind", ["asyncio", "uvloop"])
def test_terminate_process_group_falls_back_to_sigkill_after_grace_timeout(
    tmp_path: Path,
    loop_kind: str,
) -> None:
    """A leader ignoring SIGTERM is SIGKILLed with its group after grace_seconds."""
    grandchild_pid_file = tmp_path / "grandchild.pid"
    grandchild_pid_tmp = tmp_path / "grandchild.pid.tmp"

    stubborn_script = "\n".join(
        [
            "import os, signal, subprocess, sys, time",
            "from pathlib import Path",
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)",
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])",
            f"Path({str(grandchild_pid_tmp)!r}).write_text(str(child.pid))",
            f"os.replace({str(grandchild_pid_tmp)!r}, {str(grandchild_pid_file)!r})",
            "time.sleep(30)",
        ]
    )

    async def scenario() -> None:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            stubborn_script,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        grandchild_pid: int | None = None
        try:
            grandchild_pid = await _read_pid_file(grandchild_pid_file)
            started = time.perf_counter()
            await terminate_process_group(proc, grace_seconds=0.1)
            elapsed = time.perf_counter() - started

            assert proc.returncode == -signal.SIGKILL
            assert 0.05 <= elapsed < 2.0, f"unexpected grace duration {elapsed:.2f}s"
            assert await _wait_until_dead(grandchild_pid)
        finally:
            if grandchild_pid is not None:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(grandchild_pid, signal.SIGKILL)
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            if proc.returncode is None:
                await proc.wait()

    _run_on_loop(loop_kind, scenario())


def test_terminate_process_group_skips_grace_wait_when_already_exited(
    tmp_path: Path,
) -> None:
    """Normal-exit cleanup never waits for grace_seconds when the leader already exited."""

    async def scenario() -> None:
        async with _spawn_leader_with_grandchild(tmp_path, leader_output="done\n") as (
            proc,
            pid_file,
        ):
            deadline = time.monotonic() + 5.0
            while proc.returncode is None and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert proc.returncode == 0
            grandchild_pid = await _read_pid_file(pid_file)

            started = time.perf_counter()
            await terminate_process_group(proc, grace_seconds=5.0)
            elapsed = time.perf_counter() - started

            assert elapsed < 1.0, f"expected immediate cleanup, took {elapsed:.2f}s"
            assert proc.returncode == 0
            assert await _wait_until_dead(grandchild_pid)

    asyncio.run(scenario())


@pytest.mark.parametrize("loop_kind", ["asyncio", "uvloop"])
def test_terminate_process_group_preserves_sibling_child_exit_codes(
    loop_kind: str,
) -> None:
    """Graceful termination never steals exit statuses from owned sibling children."""

    async def scenario() -> None:
        target = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import time; time.sleep(30)",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        asyncio_sibling = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import sys, time; time.sleep(0.05); sys.exit(42)",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        popen_sibling = subprocess.Popen(
            [sys.executable, "-c", "import sys, time; time.sleep(0.05); sys.exit(37)"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            await terminate_process_group(target, grace_seconds=2.0)
            assert target.returncode is not None
            assert await asyncio_sibling.wait() == 42
            assert popen_sibling.wait(timeout=5.0) == 37
        finally:
            if target.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(target.pid, signal.SIGKILL)
                await target.wait()
            if asyncio_sibling.returncode is None:
                asyncio_sibling.kill()
                await asyncio_sibling.wait()
            if popen_sibling.poll() is None:
                popen_sibling.kill()
                popen_sibling.wait(timeout=5.0)

    _run_on_loop(loop_kind, scenario())


@pytest.mark.skipif(
    not (
        hasattr(os, "pidfd_open")
        and hasattr(signal, "pidfd_send_signal")
        and Path("/proc/self/task").is_dir()
    ),
    reason="Linux /proc/.../children and pidfd syscalls required",
)
def test_terminate_process_group_sigstopped_leader_kills_out_of_group_child(
    tmp_path: Path,
) -> None:
    """A SIGSTOPped leader still has its out-of-group child killed via pidfd."""
    child_pid_file = tmp_path / "child.pid"
    child_pid_tmp = tmp_path / "child.pid.tmp"

    leader_script = "\n".join(
        [
            "import os, subprocess, sys, time",
            "from pathlib import Path",
            "child = subprocess.Popen(",
            "    [sys.executable, '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)'],",
            "    start_new_session=True,",
            ")",
            f"Path({str(child_pid_tmp)!r}).write_text(str(child.pid))",
            f"os.replace({str(child_pid_tmp)!r}, {str(child_pid_file)!r})",
            "time.sleep(30)",
        ]
    )

    async def scenario() -> None:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            leader_script,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        child_pid: int | None = None
        try:
            child_pid = await _read_pid_file(child_pid_file)
            assert _process_is_running(child_pid)
            os.kill(proc.pid, signal.SIGSTOP)
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                status = Path(f"/proc/{proc.pid}/status").read_text()
                if any(
                    line.startswith("State:")
                    and line.split(":", 1)[1].lstrip().startswith("T")
                    for line in status.splitlines()
                ):
                    break
                await asyncio.sleep(0.005)

            await terminate_process_group(proc, grace_seconds=0.15)

            assert proc.returncode == -signal.SIGKILL
            assert await _wait_until_dead(child_pid)
        finally:
            if child_pid is not None:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(child_pid, signal.SIGKILL)
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            if proc.returncode is None:
                await proc.wait()

    asyncio.run(scenario())


@pytest.mark.skipif(
    not (
        hasattr(os, "pidfd_open")
        and hasattr(signal, "pidfd_send_signal")
        and Path("/proc/self/task").is_dir()
    ),
    reason="Linux /proc/.../children and pidfd syscalls required",
)
def test_terminate_process_group_kills_child_with_non_utf8_name(
    tmp_path: Path,
) -> None:
    """A child with a non-UTF-8 PR_SET_NAME does not abort pidfd cleanup."""
    child_pid_file = tmp_path / "child.pid"
    child_pid_tmp = tmp_path / "child.pid.tmp"

    child_code = (
        "import ctypes, os, signal, time\n"
        "from pathlib import Path\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        'assert ctypes.CDLL("libc.so.6").prctl(15, ctypes.c_char_p(b"\\xff"), 0, 0, 0) == 0\n'
        f"Path({str(child_pid_tmp)!r}).write_text(str(os.getpid()))\n"
        f"os.replace({str(child_pid_tmp)!r}, {str(child_pid_file)!r})\n"
        "time.sleep(30)\n"
    )
    leader_script = "\n".join(
        [
            "import signal, subprocess, sys, time",
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)",
            f"subprocess.Popen([sys.executable, '-c', {child_code!r}], start_new_session=True)",
            "time.sleep(30)",
        ]
    )

    async def scenario() -> None:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            leader_script,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        child_pid: int | None = None
        try:
            child_pid = await _read_pid_file(child_pid_file)
            assert _process_is_running(child_pid)

            await terminate_process_group(proc, grace_seconds=0.15)

            assert proc.returncode == -signal.SIGKILL
            assert await _wait_until_dead(child_pid)
        finally:
            if child_pid is not None:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(child_pid, signal.SIGKILL)
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            if proc.returncode is None:
                await proc.wait()

    asyncio.run(scenario())
