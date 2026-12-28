"""Unit tests for the dedicated executor subprocess loop thread."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import errno
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import uvloop

from tracecat.admission import io_thread
from tracecat.admission.io_thread import BackgroundLoopThread
from tracecat.auth.types import Role
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.dsl.common import create_default_execution_context
from tracecat.dsl.schemas import ActionStatement, RunActionInput, RunContext
from tracecat.executor import (
    action_runner,
    registry_artifact_mounts,
    registry_artifact_storage,
    registry_artifacts,
)
from tracecat.executor import worker as executor_worker
from tracecat.executor.secret_preprocessors import SecretEnvProjection
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.registry.lock.types import RegistryLock
from tracecat.sandbox import nsjail_protocol, subprocess_loop, unsafe_pid_executor
from tracecat.sandbox.exceptions import SandboxInfrastructureError, SandboxTimeoutError
from tracecat.sandbox.nsjail_protocol import invoke_nsjail
from tracecat.sandbox.subprocess_loop import (
    SUBPROCESS_LOOP_THREAD_NAME,
    get_subprocess_loop_thread,
    run_on_subprocess_loop,
    shutdown_subprocess_loop,
    spawn_rejoin_on_cancel,
    start_subprocess_loop,
)
from tracecat.sandbox.utils import communicate_process_group
from tracecat.temporal.worker_lifecycle import run_worker_entrypoint

_TEST_CTX_VAR: contextvars.ContextVar[str] = contextvars.ContextVar(
    "test_subprocess_loop_ctx", default="unset"
)


def _process_is_alive(pid: int) -> bool:
    """Return whether ``pid`` is running (Linux zombies count as dead)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    if not Path("/proc").is_dir():
        return True
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return False
    after_comm = stat_text.rsplit(")", 1)[-1].split()
    return not (after_comm and after_comm[0] == "Z")


def _process_exists_including_zombie(pid: int) -> bool:
    """Return True if ``pid`` is still in the process table (running or zombie)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _subprocess_threads(
    name: str = SUBPROCESS_LOOP_THREAD_NAME,
) -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == name]


@pytest.fixture(autouse=True)
async def clean_subprocess_loop() -> AsyncIterator[None]:
    await shutdown_subprocess_loop()
    yield
    await shutdown_subprocess_loop()
    assert _subprocess_threads() == []


def test_main_uvloop_keeps_running_while_invoke_nsjail_starts_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Main uvloop loop ticks freely while invoke_nsjail starts a process.

    Order/count-based proof that fails on main (where invoke_nsjail spawns on
    the uvloop thread): the spawn wrapper blocks synchronously until a sibling
    coroutine on the main uvloop loop completes 5 ticks and releases it. If the
    spawn ran on the main loop thread, the sibling could never tick and the
    gate would time out with zero ticks.
    """
    real_create = asyncio.create_subprocess_exec
    spawn_entered = threading.Event()
    release_spawn = threading.Event()
    spawn_thread_ids: list[int] = []
    spawn_loop_types: list[type[asyncio.AbstractEventLoop]] = []

    async def gated_create_subprocess_exec(
        *args: object, **kwargs: object
    ) -> asyncio.subprocess.Process:
        spawn_thread_ids.append(threading.get_ident())
        spawn_loop_types.append(type(asyncio.get_running_loop()))
        spawn_entered.set()
        # Synchronously block the spawning thread (modeling fork/vfork syscall
        # time). Only a main loop on another thread can advance ticks and set
        # release_spawn.
        released = release_spawn.wait(timeout=1.0)
        assert released, "main uvloop loop was frozen while process start ran"
        return await real_create(
            sys.executable,
            "-c",
            "print('ok')",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )

    monkeypatch.setattr(
        nsjail_protocol.asyncio,
        "create_subprocess_exec",
        gated_create_subprocess_exec,
    )

    loop = uvloop.new_event_loop()
    asyncio.set_event_loop(loop)
    start_subprocess_loop()
    try:
        main_thread_id = threading.get_ident()
        ticks_during_spawn = 0

        async def scenario() -> None:
            nonlocal ticks_during_spawn
            done = asyncio.Event()

            async def sibling_ticker() -> None:
                nonlocal ticks_during_spawn
                while not done.is_set():
                    if spawn_entered.is_set() and not release_spawn.is_set():
                        ticks_during_spawn += 1
                        if ticks_during_spawn >= 5:
                            release_spawn.set()
                    await asyncio.sleep(0)

            ticker = asyncio.create_task(sibling_ticker())
            try:
                completed = await invoke_nsjail(
                    nsjail_path=tmp_path / "nsjail",
                    job_dir=tmp_path,
                    config_text="mode: ONCE",
                    env={"TRACECAT_TEST": "1"},
                    timeout_seconds=10.0,
                    timeout_message="timed out",
                )
            finally:
                done.set()
                await ticker
                await shutdown_subprocess_loop()

            assert completed.returncode == 0
            assert completed.stdout.strip() == b"ok"

        loop.run_until_complete(scenario())

        assert ticks_during_spawn >= 5
        assert release_spawn.is_set()
        assert spawn_thread_ids == [spawn_thread_ids[0]]
        assert spawn_thread_ids[0] != main_thread_id
        assert issubclass(spawn_loop_types[0], asyncio.SelectorEventLoop)
    finally:
        loop.close()
        asyncio.set_event_loop(None)


def test_uvloop_main_and_subprocess_loop_spawn_concurrently() -> None:
    """Explicit uvloop main loop and stock SelectorEventLoop bg thread coexist cleanly.

    Verifies there is no cross-loop fork race and no SIGCHLD reaping conflict
    when both loops spawn processes concurrently under the default policy.
    """
    loop = uvloop.new_event_loop()
    asyncio.set_event_loop(loop)
    start_subprocess_loop()
    try:

        async def run_bg(i: int) -> tuple[int | None, bytes]:
            async def _op() -> tuple[int | None, bytes]:
                proc = await spawn_rejoin_on_cancel(
                    lambda: asyncio.create_subprocess_exec(
                        sys.executable,
                        "-c",
                        f"print({i})",
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        start_new_session=True,
                    )
                )
                stdout, _ = await communicate_process_group(proc, timeout=10.0)
                return proc.returncode, stdout.strip()

            return await run_on_subprocess_loop(_op)

        async def run_main(i: int) -> tuple[int | None, bytes]:
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                f"print({i})",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            stdout, _ = await communicate_process_group(proc, timeout=10.0)
            return proc.returncode, stdout.strip()

        async def scenario() -> None:
            try:
                bg_results, main_results = await asyncio.gather(
                    asyncio.gather(*(run_bg(i) for i in range(6))),
                    asyncio.gather(*(run_main(i) for i in range(4))),
                )
            finally:
                await shutdown_subprocess_loop()

            assert bg_results == [(0, str(i).encode()) for i in range(6)]
            assert main_results == [(0, str(i).encode()) for i in range(4)]

        loop.run_until_complete(scenario())
    finally:
        loop.close()
        asyncio.set_event_loop(None)


def test_run_worker_entrypoint_uses_explicit_uvloop_without_global_policy() -> None:
    """run_worker_entrypoint(loop_factory=uvloop.new_event_loop) leaves default policy."""
    observed_main_loop: list[type[asyncio.AbstractEventLoop]] = []

    async def worker_main(shutdown_event: asyncio.Event) -> None:
        observed_main_loop.append(type(asyncio.get_running_loop()))
        shutdown_event.set()

    run_worker_entrypoint(worker_main, loop_factory=uvloop.new_event_loop)

    assert observed_main_loop == [uvloop.Loop]
    assert not isinstance(asyncio.get_event_loop_policy(), uvloop.EventLoopPolicy)


def test_invoke_nsjail_works_under_uvloop_policy_when_subprocess_loop_not_started(
    tmp_path: Path,
) -> None:
    """Callers in processes with uvloop.EventLoopPolicy keep working when opt-in is off."""
    fake_nsjail = tmp_path / "fake-nsjail"
    fake_nsjail.write_text(f"#!{sys.executable}\nprint('uvloop-inline-ok')\n")
    fake_nsjail.chmod(0o700)

    previous_policy = asyncio.get_event_loop_policy()
    asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        assert get_subprocess_loop_thread() is None

        async def scenario() -> None:
            completed = await invoke_nsjail(
                nsjail_path=fake_nsjail,
                job_dir=tmp_path,
                config_text="mode: ONCE",
                env={},
                timeout_seconds=10.0,
                timeout_message="timed out",
            )
            assert completed.returncode == 0
            assert completed.stdout.strip() == b"uvloop-inline-ok"

        loop.run_until_complete(scenario())
        assert _subprocess_threads() == []
    finally:
        loop.close()
        asyncio.set_event_loop(None)
        asyncio.set_event_loop_policy(previous_policy)


@pytest.mark.anyio
async def test_invoke_nsjail_preserves_pass_fds_env_session_marker_and_timestamps(
    tmp_path: Path,
) -> None:
    """Real subprocess via invoke_nsjail preserves pass_fds, env, cwd, sid, and timing."""
    fake_nsjail = tmp_path / "fake-nsjail"
    fake_nsjail.write_text(
        f"#!{sys.executable}\n"
        "import os, re, sys\n"
        "from pathlib import Path\n"
        "cfg_path = Path(sys.argv[sys.argv.index('--config') + 1])\n"
        "cfg = cfg_path.read_text()\n"
        "m = re.search(r'^log_fd:\\s*(\\d+)$', cfg, re.M)\n"
        "assert m is not None, cfg\n"
        "log_fd = int(m.group(1))\n"
        "os.write(log_fd, b'[I][2026-12-28T00:00:00+0000] Server stops due to fatal signal (15) caught\\n')\n"
        "assert os.getsid(0) == os.getpid(), 'expected new session'\n"
        "assert os.environ.get('CUSTOM_ENV') == 'hello'\n"
        "sys.stdout.buffer.write(os.getcwd().encode() + b'\\n')\n"
        "sys.stderr.buffer.write(b'\\x00started\\x00workload-err')\n"
        "sys.exit(42)\n"
    )
    fake_nsjail.chmod(0o700)

    start_subprocess_loop()
    before_ns = time.time_ns()
    completed = await invoke_nsjail(
        nsjail_path=fake_nsjail,
        job_dir=tmp_path,
        config_text="mode: ONCE",
        env={"CUSTOM_ENV": "hello"},
        timeout_seconds=10.0,
        timeout_message="timed out",
        workload_launcher_name=".launcher.py",
        workload_launcher_script="pass\n",
        workload_started_marker=b"\x00started\x00",
    )
    after_ns = time.time_ns()

    assert completed.returncode == 42
    assert completed.stdout.strip().decode() == str(tmp_path.resolve())
    assert completed.stderr == b"workload-err"
    assert completed.workload_started is True
    assert completed.nsjail_signaled is True
    assert b"fatal signal (15)" in completed.nsjail_log
    assert completed.spawned_ns is not None
    assert completed.exited_ns is not None
    assert before_ns <= completed.spawned_ns <= completed.exited_ns <= after_ns
    assert not (tmp_path / "nsjail.cfg").exists()
    assert not (tmp_path / ".launcher.py").exists()


@pytest.mark.anyio
async def test_invoke_nsjail_reports_signal_returncode_and_timeout_kills_group(
    tmp_path: Path,
) -> None:
    """Negative signal return codes and timeout group kills stay exact."""
    start_subprocess_loop()
    signal_script = tmp_path / "self-kill"
    signal_script.write_text(
        f"#!{sys.executable}\nimport os, signal\nos.kill(os.getpid(), signal.SIGTERM)\n"
    )
    signal_script.chmod(0o700)

    signaled = await invoke_nsjail(
        nsjail_path=signal_script,
        job_dir=tmp_path,
        config_text="mode: ONCE",
        env={},
        timeout_seconds=10.0,
        timeout_message="timed out",
    )
    assert signaled.returncode == -signal.SIGTERM

    pid_file = tmp_path / "grandchild.pid"
    slow_script = tmp_path / "slow-with-child"
    slow_script.write_text(
        f"#!{sys.executable}\n"
        "import os, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"Path({str(pid_file)!r}).write_text(str(child.pid))\n"
        "time.sleep(30)\n"
    )
    slow_script.chmod(0o700)

    with pytest.raises(SandboxTimeoutError, match="custom timeout message"):
        await invoke_nsjail(
            nsjail_path=slow_script,
            job_dir=tmp_path,
            config_text="mode: ONCE",
            env={},
            timeout_seconds=0.3,
            timeout_message="custom timeout message",
        )

    if pid_file.exists():
        grandchild_pid = int(pid_file.read_text().strip())
        deadline = time.monotonic() + 2.0
        while _process_is_alive(grandchild_pid) and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert not _process_is_alive(grandchild_pid)


@pytest.mark.anyio
async def test_invoke_nsjail_start_failure_is_infrastructure_error(
    tmp_path: Path,
) -> None:
    """OSError on process launch still normalizes to SandboxInfrastructureError."""
    start_subprocess_loop()
    with pytest.raises(SandboxInfrastructureError) as exc_info:
        await invoke_nsjail(
            nsjail_path=tmp_path / "does-not-exist",
            job_dir=tmp_path,
            config_text="mode: ONCE",
            env={},
            timeout_seconds=5.0,
            timeout_message="timed out",
        )
    assert isinstance(exc_info.value.__cause__, FileNotFoundError)


@pytest.mark.anyio
async def test_cancellation_before_start_never_spawns_process() -> None:
    """A task cancelled before the background loop schedules it spawns nothing."""
    spawn_called = False
    blocker_entered = threading.Event()
    release_blocker = threading.Event()

    async def hold_loop() -> None:
        blocker_entered.set()
        # Synchronously occupy the subprocess loop thread so the second
        # submission stays queued in call_soon_threadsafe until released.
        release_blocker.wait(timeout=5.0)

    async def should_not_run() -> None:
        nonlocal spawn_called
        spawn_called = True

    # Start thread before queuing the blocker.
    await asyncio.to_thread(start_subprocess_loop)
    blocker_task = asyncio.create_task(run_on_subprocess_loop(hold_loop))
    assert await asyncio.to_thread(blocker_entered.wait, 5.0)

    queued_task = asyncio.create_task(run_on_subprocess_loop(should_not_run))
    await asyncio.sleep(0)
    queued_task.cancel()
    await asyncio.sleep(0)
    release_blocker.set()

    with pytest.raises(asyncio.CancelledError):
        await queued_task
    await blocker_task

    assert spawn_called is False


@pytest.mark.anyio
async def test_start_finishing_after_caller_cancellation_is_killed_and_reaped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A subprocess whose Popen completes after caller cancel is killed and reaped.

    Blocks inside subprocess.Popen on the background SelectorEventLoop thread
    with stdin/stdout/stderr pipes and start_new_session=True, cancels the
    caller while Popen is mid-flight, then lets Popen finish creating the live
    process. The transport cleanup must kill the process group, close all pipes
    (including stdin), and reap the child before CancelledError propagates.
    """
    real_popen = subprocess.Popen
    popen_entered = threading.Event()
    release_popen = threading.Event()
    spawned_pids: list[int] = []

    def gated_popen(*args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        popen_entered.set()
        release_popen.wait(timeout=5.0)
        proc = real_popen(*args, **kwargs)
        spawned_pids.append(proc.pid)
        return proc

    monkeypatch.setattr(subprocess, "Popen", gated_popen)

    async def run_child() -> tuple[bytes, bytes]:
        proc = await spawn_rejoin_on_cancel(
            lambda: asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                "import time; time.sleep(30)",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        )
        return await communicate_process_group(proc, timeout=30.0)

    start_subprocess_loop()
    task = asyncio.create_task(run_on_subprocess_loop(run_child))
    try:
        assert await asyncio.to_thread(popen_entered.wait, 5.0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()

        # Now let Popen finish spawning the process AFTER the caller cancelled.
        release_popen.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5.0)
    finally:
        release_popen.set()
        if not task.done():
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    assert len(spawned_pids) == 1
    pid = spawned_pids[0]
    # The child must already be killed AND reaped (no zombie) when cancel returns.
    assert not _process_exists_including_zombie(pid)


@pytest.mark.anyio
async def test_cancellation_after_create_returns_kills_group_and_grandchild(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation arriving right as create_subprocess_exec returns kills the group."""
    real_create = asyncio.create_subprocess_exec
    create_returning = threading.Event()
    release_return = threading.Event()
    pid_file = tmp_path / "child.pid"
    leader_pids: list[int] = []

    async def slow_return_create(
        *args: Any, **kwargs: Any
    ) -> asyncio.subprocess.Process:
        proc = await real_create(*args, **kwargs)
        leader_pids.append(proc.pid)
        # Wait until grandchild writes its PID before pausing return.
        deadline = time.monotonic() + 5.0
        while not pid_file.exists() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        create_returning.set()
        release_return.wait(timeout=5.0)
        return proc

    monkeypatch.setattr(
        nsjail_protocol.asyncio, "create_subprocess_exec", slow_return_create
    )

    launcher = tmp_path / "spawn-grandchild"
    launcher.write_text(
        f"#!{sys.executable}\n"
        "import subprocess, sys, time\n"
        "from pathlib import Path\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"Path({str(pid_file)!r}).write_text(str(child.pid))\n"
        "time.sleep(30)\n"
    )
    launcher.chmod(0o700)

    start_subprocess_loop()
    task = asyncio.create_task(
        invoke_nsjail(
            nsjail_path=launcher,
            job_dir=tmp_path,
            config_text="mode: ONCE",
            env={},
            timeout_seconds=30.0,
            timeout_message="timed out",
        )
    )
    try:
        assert await asyncio.to_thread(create_returning.wait, 5.0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release_return.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5.0)
    finally:
        release_return.set()
        if not task.done():
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    assert len(leader_pids) == 1
    assert not _process_exists_including_zombie(leader_pids[0])
    grandchild_pid = int(pid_file.read_text().strip())
    deadline = time.monotonic() + 2.0
    while _process_is_alive(grandchild_pid) and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert not _process_is_alive(grandchild_pid)
    assert not (tmp_path / "nsjail.cfg").exists()


@pytest.mark.anyio
async def test_contextvars_propagate_to_subprocess_loop() -> None:
    """Caller contextvars (such as trace context) are preserved on the bg loop."""
    start_subprocess_loop()
    token = _TEST_CTX_VAR.set("trace-span-123")
    try:

        async def read_ctx() -> str:
            return _TEST_CTX_VAR.get()

        observed = await run_on_subprocess_loop(read_ctx)
    finally:
        _TEST_CTX_VAR.reset(token)

    assert observed == "trace-span-123"


@pytest.mark.anyio
async def test_shutdown_waits_for_running_actions_before_stopping_thread() -> None:
    """Shutdown never stops the thread before in-flight actions finish."""
    started = threading.Event()
    allow_finish = threading.Event()

    async def in_flight_action() -> str:
        started.set()
        await asyncio.to_thread(allow_finish.wait, 5.0)
        return "completed-cleanly"

    bg_thread = start_subprocess_loop()
    action_task = asyncio.create_task(run_on_subprocess_loop(in_flight_action))
    assert await asyncio.to_thread(started.wait, 5.0)
    assert bg_thread.is_alive()

    shutdown_task = asyncio.create_task(shutdown_subprocess_loop())
    deadline = time.monotonic() + 5.0
    while not bg_thread.closed and time.monotonic() < deadline:
        await asyncio.sleep(0.005)
    assert bg_thread.closed

    # Thread must still be running and action must not have been cancelled.
    assert not shutdown_task.done()
    assert not action_task.done()
    assert bg_thread.is_alive()

    # The closing thread rejects new work directly, and run_on_subprocess_loop
    # cannot start a replacement thread during shutdown.
    with pytest.raises(RuntimeError, match="is closed"):
        await bg_thread.run(in_flight_action)
    assert get_subprocess_loop_thread() is None

    # Once the running action completes, shutdown stops and joins the thread.
    allow_finish.set()
    assert await action_task == "completed-cleanly"
    await asyncio.wait_for(shutdown_task, timeout=5.0)
    assert not bg_thread.is_alive()
    assert _subprocess_threads() == []

    # Idempotent shutdown, inline fallback when not started, and clean restart.
    await shutdown_subprocess_loop()

    async def ping() -> str:
        return "pong"

    assert await run_on_subprocess_loop(ping) == "pong"
    assert _subprocess_threads() == []

    start_subprocess_loop()
    assert await run_on_subprocess_loop(ping) == "pong"
    assert len(_subprocess_threads()) == 1


@pytest.mark.anyio
async def test_forked_child_sees_subprocess_loop_not_started() -> None:
    """After os.fork(), the child sees not-started and rejects any parent handle."""
    parent_thread = start_subprocess_loop()
    assert parent_thread.is_alive()

    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(read_fd)
        status = b"OK"
        try:
            # Singleton must be reset in the child by the at-fork hook.
            if subprocess_loop._subprocess_loop is not None:
                status = b"ERR:singleton-not-reset"
            elif get_subprocess_loop_thread() is not None:
                status = b"ERR:getter-returned-thread"
            else:

                async def _noop() -> None:
                    return None

                async def child_checks() -> None:
                    # Parent handle must refuse execution in the child.
                    try:
                        await parent_thread.run(_noop)
                    except RuntimeError as exc:
                        if "after fork" not in str(exc):
                            raise
                    else:
                        raise AssertionError("parent handle accepted child run")

                    # Without opt-in, child runs inline on its own loop thread.
                    child_main_tid = threading.get_ident()

                    async def run_true() -> tuple[int | None, int]:
                        proc = await asyncio.create_subprocess_exec(
                            sys.executable,
                            "-c",
                            "pass",
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                            start_new_session=True,
                        )
                        await communicate_process_group(proc, timeout=5.0)
                        return proc.returncode, threading.get_ident()

                    rc, ran_tid = await run_on_subprocess_loop(run_true)
                    if rc != 0 or ran_tid != child_main_tid:
                        raise AssertionError(
                            f"unexpected child rc={rc} tid={ran_tid}!={child_main_tid}"
                        )
                    if _subprocess_threads():
                        raise AssertionError("child unexpectedly spawned bg thread")

                asyncio.run(child_checks())
        except BaseException as exc:
            status = f"ERR:{type(exc).__name__}:{exc}".encode()
        finally:
            os.write(write_fd, status)
            os.close(write_fd)
            os._exit(0)

    os.close(write_fd)
    try:
        chunks = []
        while part := os.read(read_fd, 4096):
            chunks.append(part)
        _, wait_status = os.waitpid(pid, 0)
    finally:
        os.close(read_fd)

    assert os.waitstatus_to_exitcode(wait_status) == 0
    assert b"".join(chunks) == b"OK"

    # Parent's thread stays healthy after child fork.
    assert parent_thread.is_alive()

    async def parent_ok() -> str:
        return "parent-ok"

    assert await run_on_subprocess_loop(parent_ok) == "parent-ok"


def test_background_loop_thread_wait_on_cancel_and_drain_startup_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If a custom loop_factory stalls past startup timeout, the thread stops cleanly."""
    monkeypatch.setattr(io_thread, "STARTUP_TIMEOUT_SECONDS", 0.02)
    release_loop = threading.Event()

    def slow_loop_factory() -> asyncio.AbstractEventLoop:
        release_loop.wait(timeout=10.0)
        return asyncio.SelectorEventLoop()

    bg = BackgroundLoopThread(
        name="test-subprocess-startup-timeout",
        loop_factory=slow_loop_factory,
        enable_loop_lag=False,
    )
    try:
        with pytest.raises(RuntimeError, match="did not start in time"):
            bg.start()
    finally:
        release_loop.set()
        bg._thread.join(timeout=10.0)

    assert not bg.is_alive()
    assert bg.closed
    assert _subprocess_threads("test-subprocess-startup-timeout") == []


@pytest.mark.anyio
async def test_cancel_before_runner_first_step_still_settles_and_drains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation between create_task and task start still settles and drains."""
    bg = BackgroundLoopThread(
        name="test-pre-first-step-cancel",
        loop_factory=asyncio.SelectorEventLoop,
        enable_loop_lag=False,
    )
    bg.start()
    bg_loop = bg._loop
    assert bg_loop is not None

    real_create_task = bg_loop.create_task
    entered_create_task = threading.Event()
    allow_return = threading.Event()
    coro_started = False

    def paused_create_task(coro: Any, **kwargs: Any) -> asyncio.Task[Any]:
        task = real_create_task(coro, **kwargs)
        entered_create_task.set()
        allow_return.wait(timeout=5.0)
        return task

    monkeypatch.setattr(bg_loop, "create_task", paused_create_task)

    async def should_never_start() -> str:
        nonlocal coro_started
        coro_started = True
        return "unexpected"

    caller = asyncio.create_task(bg.run(should_never_start, wait_on_cancel=True))
    try:
        assert await asyncio.to_thread(entered_create_task.wait, 5.0)
        # Cancel caller while _schedule_on_loop is paused inside create_task,
        # before state.task is published, so task.cancel() runs pre-first-step.
        caller.cancel()
        await asyncio.sleep(0)
        allow_return.set()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(caller, timeout=2.0)

        assert coro_started is False
        # Active count must be released so drain shutdown completes promptly.
        await asyncio.wait_for(bg.aclose(drain=True), timeout=2.0)
    finally:
        allow_return.set()
        monkeypatch.undo()
        if not caller.done():
            caller.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(caller, timeout=1.0)
        if bg.is_alive():
            await bg.aclose(drain=False)

    assert not bg.is_alive()


@pytest.mark.anyio
async def test_repeated_cancel_during_spawn_still_terminates_process() -> None:
    """A second cancellation while waiting for spawn still kills and reaps the child."""
    spawn_entered = asyncio.Event()
    release_spawn = asyncio.Event()
    spawned_procs: list[asyncio.subprocess.Process] = []
    terminated_pids: list[int] = []

    async def gated_spawn() -> asyncio.subprocess.Process:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import time; time.sleep(30)",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        spawned_procs.append(proc)
        spawn_entered.set()
        await release_spawn.wait()
        return proc

    async def tracking_terminate(proc: asyncio.subprocess.Process) -> None:
        terminated_pids.append(proc.pid)
        await subprocess_loop.terminate_process_group(proc)

    task = asyncio.create_task(
        spawn_rejoin_on_cancel(gated_spawn, terminate=tracking_terminate)
    )
    try:
        await asyncio.wait_for(spawn_entered.wait(), timeout=5.0)
        # First cancel enters spawn_rejoin_on_cancel's cleanup handler.
        task.cancel()
        await asyncio.sleep(0)
        # Second cancel arrives while still waiting for gated_spawn to finish.
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()

        release_spawn.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5.0)
    finally:
        release_spawn.set()
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        for proc in spawned_procs:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                with contextlib.suppress(Exception):
                    await proc.wait()

    assert len(spawned_procs) == 1
    assert terminated_pids == [spawned_procs[0].pid]
    assert not _process_exists_including_zombie(spawned_procs[0].pid)


@pytest.mark.anyio
async def test_cancelled_spawn_with_full_output_pipes_does_not_hang(
    tmp_path: Path,
) -> None:
    """Cancelled spawn drains full stdout/stderr pipes so process.wait() cannot hang."""
    spawn_entered = asyncio.Event()
    release_spawn = asyncio.Event()
    spawned_procs: list[asyncio.subprocess.Process] = []
    pipe_filled_marker = tmp_path / "pipe-filled"

    async def gated_noisy_spawn() -> asyncio.subprocess.Process:
        child_script = "\n".join(
            [
                "import os, time",
                "chunk = b'x' * 4096",
                "written = 0",
                "marked = False",
                "while written < 1024 * 1024:",
                "    written += os.write(1, chunk)",
                "    if not marked and written >= 131072:",
                f"        open({str(pipe_filled_marker)!r}, 'w').write(str(written))",
                "        marked = True",
                "time.sleep(30)",
            ]
        )
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            child_script,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        spawned_procs.append(proc)
        # Wait deterministically until the child has written past StreamReader's
        # 128 KiB pause threshold and the stdout pipe transport has paused.
        deadline = time.monotonic() + 5.0
        proc_any: Any = proc
        stdout_transport = proc_any._transport.get_pipe_transport(1)
        while time.monotonic() < deadline:
            if pipe_filled_marker.exists() and not stdout_transport.is_reading():
                break
            await asyncio.sleep(0.005)
        assert pipe_filled_marker.exists(), "child did not fill stdout buffer"
        assert not stdout_transport.is_reading(), (
            "expected stdout transport to pause reading under backpressure"
        )
        spawn_entered.set()
        await release_spawn.wait()
        return proc

    task = asyncio.create_task(spawn_rejoin_on_cancel(gated_noisy_spawn))
    try:
        await asyncio.wait_for(spawn_entered.wait(), timeout=5.0)
        task.cancel()
        await asyncio.sleep(0)
        release_spawn.set()

        done, _ = await asyncio.wait({task}, timeout=5.0)
        assert done, "cancelled spawn hung waiting on full output pipes"
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release_spawn.set()
        for proc in spawned_procs:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
            if proc.stdout is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.stdout.read(), timeout=1.0)
            if proc.stderr is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.stderr.read(), timeout=1.0)
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(task, timeout=1.0)

    assert len(spawned_procs) == 1
    assert not _process_exists_including_zombie(spawned_procs[0].pid)


@pytest.mark.anyio
async def test_worker_shutdown_calls_shutdown_subprocess_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ExecutorWorker shuts down the subprocess loop after backend shutdown."""
    order: list[str] = []

    @contextmanager
    def fake_lifecycle():
        @asynccontextmanager
        async def fake_readiness():
            yield

        yield fake_readiness()

    class _FakeGateway:
        async def start(self) -> None:
            order.append("gateway_start")

        async def stop(self) -> None:
            order.append("gateway_stop")

    def fake_start_subprocess_loop() -> None:
        order.append("subprocess_loop_start")

    async def fake_shutdown_backend() -> None:
        order.append("backend_shutdown")

    async def fake_shutdown_subprocess_loop() -> None:
        order.append("subprocess_loop_shutdown")

    async def fake_shutdown_lease_store() -> None:
        order.append("lease_store_shutdown")

    monkeypatch.setattr(executor_worker, "executor_lifecycle", fake_lifecycle)
    monkeypatch.setattr(executor_worker, "validate_gateway_config", lambda: None)
    monkeypatch.setattr(executor_worker, "verify_rls_enforceable_login", AsyncMock())
    monkeypatch.setattr(executor_worker, "sandbox_cgroup", lambda: None)
    monkeypatch.setattr(
        executor_worker, "initialize_platform_tracing", lambda _name: None
    )
    monkeypatch.setattr(executor_worker, "initialize_platform_metrics", lambda: None)
    monkeypatch.setattr(
        executor_worker, "initialize_executor_sentry_from_environment", lambda: None
    )
    monkeypatch.setattr(executor_worker.loop_lag, "start", lambda: None)
    monkeypatch.setattr(executor_worker.loop_lag, "stop", AsyncMock())
    monkeypatch.setattr(executor_worker, "ActionGateway", _FakeGateway)
    monkeypatch.setattr(
        executor_worker, "start_subprocess_loop", fake_start_subprocess_loop
    )
    monkeypatch.setattr(
        executor_worker,
        "initialize_executor_backend",
        AsyncMock(side_effect=RuntimeError("synthetic startup abort")),
    )
    monkeypatch.setattr(
        executor_worker, "shutdown_executor_backend", fake_shutdown_backend
    )
    monkeypatch.setattr(executor_worker, "close_storage_client_cache", AsyncMock())
    monkeypatch.setattr(
        executor_worker, "shutdown_subprocess_loop", fake_shutdown_subprocess_loop
    )
    monkeypatch.setattr(
        executor_worker, "shutdown_lease_store", fake_shutdown_lease_store
    )
    monkeypatch.setattr(executor_worker, "shutdown_platform_metrics", lambda: None)
    monkeypatch.setattr(executor_worker, "shutdown_platform_tracing", lambda: None)
    fake_runner = MagicMock()
    fake_runner.registry_artifacts.ensure_swept = AsyncMock()
    monkeypatch.setattr(executor_worker, "get_action_runner", lambda: fake_runner)

    with pytest.raises(RuntimeError, match="synthetic startup abort"):
        await executor_worker.main(asyncio.Event())

    assert order == [
        "subprocess_loop_start",
        "gateway_start",
        "backend_shutdown",
        "gateway_stop",
        "subprocess_loop_shutdown",
        "lease_store_shutdown",
    ]


@pytest.mark.anyio
async def test_all_per_action_callers_spawn_on_subprocess_loop_thread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All four per-action executor modules run create_subprocess_exec on the bg thread."""
    start_subprocess_loop()
    main_tid = threading.get_ident()
    observed: dict[str, tuple[int, str, bool]] = {}

    class _FakeProc:
        returncode = 0
        pid = 999_999

    def _recorder(label: str):
        async def _fake_create(*_args: object, **_kwargs: object) -> _FakeProc:
            observed[label] = (
                threading.get_ident(),
                threading.current_thread().name,
                isinstance(asyncio.get_running_loop(), asyncio.SelectorEventLoop),
            )
            return _FakeProc()

        return _fake_create

    async def _fake_communicate(
        *_args: object, **_kwargs: object
    ) -> tuple[bytes, bytes]:
        return b"3 1 2\n", b""

    # 1. nsjail_protocol.invoke_nsjail
    monkeypatch.setattr(
        nsjail_protocol.asyncio, "create_subprocess_exec", _recorder("nsjail")
    )
    monkeypatch.setattr(nsjail_protocol, "communicate_process_group", _fake_communicate)
    await invoke_nsjail(
        nsjail_path=tmp_path / "nsjail",
        job_dir=tmp_path,
        config_text="mode: ONCE",
        env={},
        timeout_seconds=5.0,
        timeout_message="timed out",
    )

    # 2. unsafe_pid_executor.UnsafePidExecutor._create_venv
    monkeypatch.setattr(
        unsafe_pid_executor.asyncio, "create_subprocess_exec", _recorder("unsafe_pid")
    )
    monkeypatch.setattr(
        unsafe_pid_executor, "communicate_process_group", _fake_communicate
    )
    pid_executor = unsafe_pid_executor.UnsafePidExecutor(cache_dir=str(tmp_path))
    await pid_executor._create_venv(tmp_path / "venv")

    # 3. registry_artifact_mounts.mount_squashfs & _sync_loop_device_nodes
    monkeypatch.setattr(registry_artifact_mounts, "is_mount", lambda _path: False)
    monkeypatch.setattr(
        registry_artifact_mounts.asyncio,
        "create_subprocess_exec",
        _recorder("mount_squashfs"),
    )
    monkeypatch.setattr(
        registry_artifact_mounts, "communicate_process_group", _fake_communicate
    )
    await registry_artifact_mounts.mount_squashfs(
        tmp_path / "img.sqfs", tmp_path / "mnt"
    )
    monkeypatch.setattr(
        registry_artifact_mounts.asyncio,
        "create_subprocess_exec",
        _recorder("sync_loop_nodes"),
    )
    await registry_artifact_mounts._sync_loop_device_nodes()

    # 4. action_runner.ActionRunner._execute_direct
    monkeypatch.setattr(
        action_runner, "_direct_subprocess_command", lambda _p: ["/bin/true"]
    )
    monkeypatch.setattr(
        action_runner.asyncio,
        "create_subprocess_exec",
        _recorder("direct_action"),
    )

    async def _fake_direct_communicate(
        *_args: object, **_kwargs: object
    ) -> tuple[bytes, bytes]:
        return b'{"success": true, "result": 7}', b""

    monkeypatch.setattr(
        action_runner, "communicate_process_group", _fake_direct_communicate
    )

    wf_id = WorkflowUUID.new_uuid4()
    role = Role(
        type="service",
        service_id="tracecat-executor",
        user_id=uuid4(),
        workspace_id=uuid4(),
        organization_id=uuid4(),
        scopes=SERVICE_PRINCIPAL_SCOPES["tracecat-executor"],
    )
    run_input = RunActionInput(
        task=ActionStatement(ref="r", action="core.noop", args={}),
        exec_context=create_default_execution_context(),
        run_context=RunContext(
            wf_id=wf_id,
            wf_run_id=uuid4(),
            wf_exec_id=f"{wf_id.short()}/exec_test",
            environment="test",
            logical_time=datetime.now(UTC),
        ),
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "test-version"},
            actions={"core.noop": "tracecat_registry"},
        ),
    )
    runner = action_runner.ActionRunner(cache_dir=tmp_path / "cache")
    result = await runner._execute_direct(
        input=run_input,
        role=role,
        registry_paths=[],
        secret_projection=SecretEnvProjection(env={}, mask_values=set()),
        timeout=5.0,
    )
    assert result == 7

    # 5. registry_artifacts._extract_image & _squashfs_extracted_size
    monkeypatch.setattr(
        registry_artifacts.shutil, "which", lambda _cmd: "/usr/bin/unsquashfs"
    )
    monkeypatch.setattr(
        registry_artifacts.asyncio,
        "create_subprocess_exec",
        _recorder("extract_image"),
    )
    monkeypatch.setattr(
        registry_artifacts, "communicate_process_group", _fake_communicate
    )
    artifact = registry_artifacts.SquashfsArtifact(
        uri="s3://bucket/a.squashfs", cache_key="abc"
    )
    await artifact._extract_image(tmp_path / "img.sqfs", tmp_path / "extract")

    async def _fake_listing_communicate(
        *_args: object, **_kwargs: object
    ) -> tuple[bytes, bytes]:
        return b"-rw-r--r-- 0/0 100 2026-01-01 00:00 squashfs-root/a.py\n", b""

    monkeypatch.setattr(
        registry_artifacts.asyncio,
        "create_subprocess_exec",
        _recorder("squashfs_size"),
    )
    monkeypatch.setattr(
        registry_artifacts, "communicate_process_group", _fake_listing_communicate
    )
    await artifact._squashfs_extracted_size(tmp_path / "img.sqfs", allocation_unit=4096)

    # 6. registry_artifact_storage._unmount
    monkeypatch.setattr(
        registry_artifact_storage.shutil, "which", lambda _cmd: "/bin/umount"
    )
    monkeypatch.setattr(
        registry_artifact_storage.asyncio,
        "create_subprocess_exec",
        _recorder("umount"),
    )
    monkeypatch.setattr(
        registry_artifact_storage, "communicate_process_group", _fake_communicate
    )
    cache = registry_artifacts.RegistryArtifactCache(tmp_path / "storage-cache")
    assert await cache._unmount(tmp_path / "mnt") is True

    for label in (
        "nsjail",
        "unsafe_pid",
        "mount_squashfs",
        "sync_loop_nodes",
        "direct_action",
        "extract_image",
        "squashfs_size",
        "umount",
    ):
        tid, thread_name, is_selector = observed[label]
        assert tid != main_tid, f"{label} ran on main thread"
        assert thread_name == SUBPROCESS_LOOP_THREAD_NAME
        assert is_selector is True


@pytest.mark.anyio
async def test_shutdown_drain_timeout_leaves_cleanup_running_and_proceeds() -> None:
    """Drain timeout leaves in-flight cleanup undisturbed while later teardown runs."""
    started = threading.Event()
    allow_finish = threading.Event()
    cleanup_cancelled = False
    later_shutdown_ran = False

    async def in_flight_cleanup() -> str:
        nonlocal cleanup_cancelled
        started.set()
        try:
            await asyncio.to_thread(allow_finish.wait, 5.0)
        except asyncio.CancelledError:
            cleanup_cancelled = True
            raise
        return "cleanup-finished"

    bg = BackgroundLoopThread(
        name="test-drain-timeout",
        loop_factory=asyncio.SelectorEventLoop,
        enable_loop_lag=False,
    )
    bg.start()
    action_task = asyncio.create_task(bg.run(in_flight_cleanup, wait_on_cancel=True))
    try:
        assert await asyncio.to_thread(started.wait, 5.0)
        await asyncio.wait_for(
            bg.aclose(drain=True, drain_timeout_seconds=0.05),
            timeout=5.0,
        )
        # Downstream teardown runs immediately after bounded drain timeout.
        later_shutdown_ran = True
        assert later_shutdown_ran is True

        # In-flight cleanup is NOT cancelled and its caller is NOT released early.
        assert bg.closed is True
        assert bg.is_alive() is True
        assert not action_task.done()
        assert cleanup_cancelled is False
        with pytest.raises(RuntimeError, match="is closed"):
            await bg.run(in_flight_cleanup, wait_on_cancel=True)

        # Once cleanup finishes, its caller completes cleanly.
        allow_finish.set()
        assert await asyncio.wait_for(action_task, timeout=5.0) == "cleanup-finished"
        assert cleanup_cancelled is False
    finally:
        allow_finish.set()
        if not action_task.done():
            action_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.wait_for(action_task, timeout=2.0)
        if bg._loop is not None and not bg._loop.is_closed():
            with contextlib.suppress(RuntimeError):
                bg._loop.call_soon_threadsafe(bg._loop.stop)
        await asyncio.to_thread(bg._thread.join, 5.0)


@pytest.mark.anyio
async def test_cancelling_aclose_during_drain_leaves_cleanup_running() -> None:
    """Cancelling aclose(drain=True) mid-drain does not cancel running cleanups."""
    started = threading.Event()
    allow_finish = threading.Event()
    cleanup_cancelled = False

    async def running_cleanup() -> str:
        nonlocal cleanup_cancelled
        started.set()
        try:
            await asyncio.to_thread(allow_finish.wait, 5.0)
        except asyncio.CancelledError:
            cleanup_cancelled = True
            raise
        return "done"

    bg = BackgroundLoopThread(
        name="test-cancel-aclose-drain",
        loop_factory=asyncio.SelectorEventLoop,
        enable_loop_lag=False,
    )
    bg.start()
    action_task = asyncio.create_task(bg.run(running_cleanup, wait_on_cancel=True))
    try:
        assert await asyncio.to_thread(started.wait, 5.0)
        close_task = asyncio.create_task(
            bg.aclose(drain=True, drain_timeout_seconds=30.0)
        )
        deadline = time.monotonic() + 5.0
        while not bg.closed and time.monotonic() < deadline:
            await asyncio.sleep(0.005)
        assert bg.closed

        close_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(close_task, timeout=5.0)

        assert bg.is_alive() is True
        assert not action_task.done()
        assert cleanup_cancelled is False
        with pytest.raises(RuntimeError, match="is closed"):
            await bg.run(running_cleanup, wait_on_cancel=True)

        allow_finish.set()
        assert await asyncio.wait_for(action_task, timeout=5.0) == "done"
    finally:
        allow_finish.set()
        if not action_task.done():
            action_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.wait_for(action_task, timeout=2.0)
        if bg._loop is not None and not bg._loop.is_closed():
            with contextlib.suppress(RuntimeError):
                bg._loop.call_soon_threadsafe(bg._loop.stop)
        await asyncio.to_thread(bg._thread.join, 5.0)


@pytest.mark.anyio
async def test_fallback_pidfd_watcher_handles_emfile_without_leaking_child(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When os.pidfd_open fails with EMFILE, fallback reaps cleanly or kills group."""
    watcher = subprocess_loop._build_fallback_pidfd_watcher()
    reaped: list[tuple[int, int]] = []
    reaped_event = asyncio.Event()

    def on_exit(pid: int, returncode: int) -> None:
        reaped.append((pid, returncode))
        reaped_event.set()

    def fail_pidfd_open(_pid: int, _flags: int = 0) -> int:
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(os, "pidfd_open", fail_pidfd_open, raising=False)

    proc = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.exit(7)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        watcher.add_child_handler(proc.pid, on_exit)
        await asyncio.wait_for(reaped_event.wait(), timeout=5.0)
        assert reaped == [(proc.pid, 7)]
        assert not _process_exists_including_zombie(proc.pid)
    finally:
        watcher.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait()

    # Double failure (EMFILE + thread exhaustion) kills the entire process
    # group (including descendants) and reaps the leader immediately.
    watcher2: Any = subprocess_loop._build_fallback_pidfd_watcher()
    monkeypatch.setattr(
        watcher2._fallback,
        "add_child_handler",
        MagicMock(side_effect=RuntimeError("cannot start thread")),
    )
    grandchild_pid_file = tmp_path / "grandchild.pid"
    sleeper = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import subprocess, sys, time\n"
                "from pathlib import Path\n"
                "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
                f"Path({str(grandchild_pid_file)!r}).write_text(str(child.pid))\n"
                "time.sleep(30)\n"
            ),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    grandchild_pid: int | None = None
    try:
        deadline = time.monotonic() + 5.0
        while not grandchild_pid_file.exists() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert grandchild_pid_file.exists()
        grandchild_pid = int(grandchild_pid_file.read_text().strip())
        assert _process_is_alive(grandchild_pid)

        with pytest.raises(RuntimeError, match="cannot start thread"):
            watcher2.add_child_handler(sleeper.pid, on_exit)
        assert not _process_exists_including_zombie(sleeper.pid)
        deadline = time.monotonic() + 2.0
        while _process_is_alive(grandchild_pid) and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert not _process_is_alive(grandchild_pid)
    finally:
        watcher2.close()
        if grandchild_pid is not None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(grandchild_pid, signal.SIGKILL)
        if sleeper.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(sleeper.pid, signal.SIGKILL)
            sleeper.wait()


@pytest.mark.anyio
async def test_watcher_install_skips_cleanly_when_policy_lacks_child_watcher_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Python 3.14+ policies without get_child_watcher/set_child_watcher skip cleanly."""

    class _Py314LikePolicy:
        pass

    monkeypatch.setattr(asyncio, "get_event_loop_policy", lambda: _Py314LikePolicy())
    thread = start_subprocess_loop()
    assert thread.is_alive()
    await shutdown_subprocess_loop()
    assert not thread.is_alive()
