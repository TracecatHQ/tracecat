"""Host-side nsjail setup and launch attribution tests."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import io
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any, BinaryIO, NoReturn, cast
from unittest.mock import AsyncMock

import pytest

from tracecat.sandbox import executor as executor_module
from tracecat.sandbox import nsjail_protocol
from tracecat.sandbox.exceptions import (
    PackageInstallError,
    SandboxInfrastructureError,
    SandboxTimeoutError,
)
from tracecat.sandbox.executor import (
    _WORKLOAD_LAUNCHER_NAME,
    _WORKLOAD_LAUNCHER_SCRIPT,
    _WORKLOAD_STARTED_MARKER,
    ActionSandboxConfig,
    NsjailExecutor,
)
from tracecat.sandbox.nsjail_protocol import (
    NsjailCompletedProcess,
    invoke_nsjail,
    scan_nsjail_log,
)
from tracecat.sandbox.service import SandboxService
from tracecat.sandbox.types import SandboxConfig, SandboxErrorCode, SandboxResult


@pytest.mark.anyio
async def test_missing_nsjail_binary_is_infrastructure_failure(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    executor = NsjailExecutor(
        nsjail_path=str(tmp_path / "missing-nsjail"),
        rootfs_path=str(tmp_path / "rootfs"),
        cache_dir=str(tmp_path / "cache"),
    )

    with pytest.raises(SandboxInfrastructureError) as exc_info:
        await executor.execute_action(
            job_dir,
            ActionSandboxConfig(
                registry_paths=[],
                tracecat_app_dir=tmp_path,
                network=None,
            ),
        )

    assert isinstance(exc_info.value.__cause__, FileNotFoundError)
    assert not (job_dir / "nsjail.cfg").exists()


@pytest.mark.anyio
async def test_executor_owned_file_write_is_infrastructure_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_write_text = Path.write_text

    def fail_config_write(
        path: Path,
        data: str,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
    ) -> int:
        if path.name == "nsjail.cfg":
            raise OSError("synthetic host filesystem failure")
        return original_write_text(
            path,
            data,
            encoding=encoding,
            errors=errors,
            newline=newline,
        )

    monkeypatch.setattr(Path, "write_text", fail_config_write)

    with pytest.raises(SandboxInfrastructureError) as exc_info:
        await invoke_nsjail(
            nsjail_path=tmp_path / "missing-nsjail",
            job_dir=tmp_path,
            config_text="mode: ONCE",
            env={},
            timeout_seconds=1,
            timeout_message="synthetic timeout",
        )

    assert isinstance(exc_info.value.__cause__, OSError)
    assert not (tmp_path / "nsjail.cfg").exists()


@pytest.mark.anyio
async def test_timeout_is_reported_and_config_cleaned_up(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def raise_timeout(*args: object, **kwargs: object) -> None:
        raise TimeoutError

    monkeypatch.setattr(
        nsjail_protocol,
        "communicate_process_group",
        raise_timeout,
    )

    with pytest.raises(SandboxTimeoutError, match="synthetic timeout"):
        await invoke_nsjail(
            nsjail_path=Path("/bin/sh"),
            job_dir=tmp_path,
            config_text="mode: ONCE",
            env={},
            timeout_seconds=1,
            timeout_message="synthetic timeout",
        )

    assert not (tmp_path / "nsjail.cfg").exists()


async def _run_phase(tmp_path: Path, job_dir: Path, phase: str) -> SandboxResult:
    executor = NsjailExecutor(
        nsjail_path=str(tmp_path / "nsjail"),
        rootfs_path=str(tmp_path / "rootfs"),
        cache_dir=str(tmp_path / "cache"),
    )
    if phase == "install":
        return await executor.execute_install(job_dir, "deadbeef")
    if phase == "execute":
        return await executor.execute(job_dir, SandboxConfig())
    return await executor.execute_action(
        job_dir,
        ActionSandboxConfig(
            registry_paths=[],
            tracecat_app_dir=tmp_path,
            network=None,
        ),
    )


@pytest.mark.parametrize(
    ("phase", "expected_script"),
    [
        pytest.param("install", "/work/install.py", id="install"),
        pytest.param("execute", "/work/wrapper.py", id="script"),
        pytest.param("action", "/work/minimal_runner.py", id="action"),
    ],
)
@pytest.mark.parametrize(
    ("workload_started", "expected_code"),
    [
        pytest.param(
            False,
            SandboxErrorCode.INFRASTRUCTURE_FAILURE,
            id="launch-failure-before-workload-start",
        ),
        pytest.param(
            True,
            SandboxErrorCode.WORKLOAD_FAILURE,
            id="workload-exit-255-after-start",
        ),
    ],
)
@pytest.mark.anyio
async def test_invocation_marker_attributes_exit_255_for_every_phase(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    expected_script: str,
    workload_started: bool,
    expected_code: SandboxErrorCode,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()

    async def fake_invoke_nsjail(**kwargs: object) -> NsjailCompletedProcess:
        config_text = cast(str, kwargs["config_text"])
        assert f"/work/{_WORKLOAD_LAUNCHER_NAME}" in config_text
        assert expected_script in config_text
        assert kwargs["workload_launcher_name"] == _WORKLOAD_LAUNCHER_NAME
        assert kwargs["workload_launcher_script"] == _WORKLOAD_LAUNCHER_SCRIPT
        assert kwargs["workload_started_marker"] == _WORKLOAD_STARTED_MARKER
        return NsjailCompletedProcess(
            returncode=0xFF,
            stdout=b"",
            stderr=b"",
            workload_started=workload_started,
            nsjail_log=b"",
            nsjail_signaled=False,
        )

    monkeypatch.setattr(executor_module, "invoke_nsjail", fake_invoke_nsjail)
    result = await _run_phase(tmp_path, job_dir, phase)

    assert result.success is False
    assert result.error_code is expected_code


@pytest.mark.anyio
async def test_nsjail_private_log_is_passed_at_info_level(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launched_configs: list[str] = []
    launched_fds: list[int] = []

    async def capture_launch(*args: str, **kwargs: object) -> NoReturn:
        launched_configs.append(Path(args[2]).read_text())
        launched_fds.extend(cast(tuple[int, ...], kwargs["pass_fds"]))
        raise OSError("synthetic launch failure")

    monkeypatch.setattr(
        nsjail_protocol.asyncio, "create_subprocess_exec", capture_launch
    )

    with pytest.raises(SandboxInfrastructureError):
        await invoke_nsjail(
            nsjail_path=tmp_path / "nsjail",
            job_dir=tmp_path,
            config_text="mode: ONCE",
            env={},
            timeout_seconds=1,
            timeout_message="synthetic timeout",
        )

    (log_fd,) = launched_fds
    (config_text,) = launched_configs
    assert f"\nlog_fd: {log_fd}\n" in config_text
    assert "\nlog_level: INFO\n" in config_text


_FATAL_SIGNAL_RECORD = (
    b"[I][2026-10-19T18:03:23+0000] Server stops due to fatal signal (15) caught. "
    b"Exiting\n"
)


@pytest.mark.parametrize(
    ("nsjail_log", "expected"),
    [
        pytest.param(_FATAL_SIGNAL_RECORD, True, id="fatal-signal-record"),
        pytest.param(
            b"[I][t] pid=9 ([STANDALONE MODE]) terminated with signal: SIGKILL (9), "
            b"(PIDs left: 0)\n",
            False,
            id="sigkill-without-record",
        ),
        pytest.param(
            b"[W][t][9] f():1 Server stops due to fatal signal (15) caught\n",
            False,
            id="record-text-in-other-message",
        ),
        pytest.param(b"", False, id="empty-log"),
    ],
)
def test_nsjail_log_scan_reads_fatal_signal_record(
    nsjail_log: bytes, expected: bool
) -> None:
    assert scan_nsjail_log(io.BytesIO(nsjail_log)).nsjail_signaled is expected


def test_nsjail_log_scan_keeps_record_and_bounded_tail_after_noisy_log() -> None:
    warning = b"[W][t] Maximum number of UDP flows reached, dropping packet\n"
    noisy_log = io.BytesIO(
        _FATAL_SIGNAL_RECORD + warning * (2 * 1024 * 1024 // len(warning))
    )

    scan = scan_nsjail_log(noisy_log)

    assert scan.nsjail_signaled is True
    assert len(scan.tail) == 1024 * 1024
    assert scan.tail.endswith(warning)


@pytest.mark.anyio
async def test_nsjail_log_creation_failure_is_infrastructure_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_log_creation() -> NoReturn:
        raise OSError(errno.EMFILE, "Too many open files")

    create_process = AsyncMock()
    monkeypatch.setattr(nsjail_protocol.tempfile, "TemporaryFile", fail_log_creation)
    monkeypatch.setattr(
        nsjail_protocol.asyncio, "create_subprocess_exec", create_process
    )

    with pytest.raises(SandboxInfrastructureError):
        await invoke_nsjail(
            nsjail_path=tmp_path / "nsjail",
            job_dir=tmp_path,
            config_text="",
            env={},
            timeout_seconds=1,
            timeout_message="timed out",
        )
    create_process.assert_not_called()


@pytest.mark.parametrize("phase", ["install", "execute", "action"])
@pytest.mark.parametrize(
    ("nsjail_signaled", "expected_code"),
    [
        pytest.param(True, SandboxErrorCode.INFRASTRUCTURE_FAILURE, id="signaled"),
        pytest.param(False, SandboxErrorCode.RESOURCE_LIMIT_EXCEEDED, id="unsignaled"),
    ],
)
@pytest.mark.anyio
async def test_nsjail_fatal_signal_attributes_exit_137_for_every_phase(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    nsjail_signaled: bool,
    expected_code: SandboxErrorCode,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    # NSTUN lines mention "tun", which must not add a TUN hint to a drain kill.
    nsjail_log = b"[I][t] nstun: started\n"
    if nsjail_signaled:
        nsjail_log += _FATAL_SIGNAL_RECORD

    async def fake_invoke_nsjail(**kwargs: object) -> NsjailCompletedProcess:
        return NsjailCompletedProcess(
            returncode=137,
            stdout=b"",
            stderr=b"",
            workload_started=True,
            nsjail_log=nsjail_log,
            nsjail_signaled=nsjail_signaled,
        )

    monkeypatch.setattr(executor_module, "invoke_nsjail", fake_invoke_nsjail)
    result = await _run_phase(tmp_path, job_dir, phase)

    assert result.success is False
    assert result.exit_code == 137
    assert result.error_code is expected_code
    if nsjail_signaled:
        assert "/dev/net/tun" not in (result.error or "")
        if phase != "install":
            assert result.error == "Sandbox host stopped before the workload finished"


@pytest.mark.parametrize("phase", ["execute", "action"])
@pytest.mark.parametrize(
    ("nsjail_signaled", "expected_code"),
    [
        pytest.param(True, SandboxErrorCode.INFRASTRUCTURE_FAILURE, id="signaled"),
        pytest.param(False, SandboxErrorCode.WORKLOAD_FAILURE, id="unsignaled"),
    ],
)
@pytest.mark.anyio
async def test_drain_kill_during_result_write_is_infrastructure_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    nsjail_signaled: bool,
    expected_code: SandboxErrorCode,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    (job_dir / "result.json").write_text('{"success": tr')

    async def fake_invoke_nsjail(**kwargs: object) -> NsjailCompletedProcess:
        return NsjailCompletedProcess(
            returncode=137,
            stdout=b"",
            stderr=b"",
            workload_started=True,
            nsjail_log=_FATAL_SIGNAL_RECORD if nsjail_signaled else b"",
            nsjail_signaled=nsjail_signaled,
        )

    monkeypatch.setattr(executor_module, "invoke_nsjail", fake_invoke_nsjail)
    result = await _run_phase(tmp_path, job_dir, phase)

    assert result.success is False
    assert result.error_code is expected_code


@pytest.mark.parametrize(
    "untrusted_code",
    ["synthetic.unknown", SandboxErrorCode.INFRASTRUCTURE_FAILURE],
)
@pytest.mark.parametrize("phase", ["execute", "action"])
@pytest.mark.anyio
async def test_untrusted_result_error_code_cannot_claim_platform_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    untrusted_code: str,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    (job_dir / "result.json").write_text(
        f'{{"success": false, "error_code": "{untrusted_code}"}}'
    )

    async def fake_invoke_nsjail(**kwargs: object) -> NsjailCompletedProcess:
        return NsjailCompletedProcess(
            returncode=0xFF,
            stdout=b"",
            stderr=b"",
            workload_started=True,
            nsjail_log=b"",
            nsjail_signaled=False,
        )

    monkeypatch.setattr(executor_module, "invoke_nsjail", fake_invoke_nsjail)
    result = await _run_phase(tmp_path, job_dir, phase)

    assert result.success is False
    assert result.error_code is SandboxErrorCode.WORKLOAD_FAILURE


@pytest.mark.anyio
async def test_workload_start_proof_is_scoped_to_each_nsjail_invocation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invocation = 0

    class FakeProcess:
        returncode = 0xFF

    async def fake_create_subprocess_exec(
        *args: object, **kwargs: object
    ) -> FakeProcess:
        launcher_path = tmp_path / _WORKLOAD_LAUNCHER_NAME
        assert launcher_path.read_text() == _WORKLOAD_LAUNCHER_SCRIPT
        return FakeProcess()

    async def fake_communicate_process_group(
        process: object,
        *,
        timeout: float,
        terminate: object = None,
    ) -> tuple[bytes, bytes]:
        nonlocal invocation
        invocation += 1
        if invocation == 1:
            return b"first stdout", _WORKLOAD_STARTED_MARKER + b"first stderr"
        return b"second stdout", b"second stderr"

    monkeypatch.setattr(
        nsjail_protocol.asyncio,
        "create_subprocess_exec",
        fake_create_subprocess_exec,
    )
    monkeypatch.setattr(
        nsjail_protocol,
        "communicate_process_group",
        fake_communicate_process_group,
    )

    async def run_once() -> NsjailCompletedProcess:
        return await invoke_nsjail(
            nsjail_path=tmp_path / "nsjail",
            job_dir=tmp_path,
            config_text="mode: ONCE",
            env={},
            timeout_seconds=1,
            timeout_message="synthetic timeout",
            workload_launcher_name=_WORKLOAD_LAUNCHER_NAME,
            workload_launcher_script=_WORKLOAD_LAUNCHER_SCRIPT,
            workload_started_marker=_WORKLOAD_STARTED_MARKER,
        )

    first = await run_once()
    # A workload-controlled file from an earlier phase must not affect the
    # next invocation's attribution.
    (tmp_path / ".tracecat-workload-started").touch()
    second = await run_once()

    assert first.workload_started is True
    assert first.stderr == b"first stderr"
    assert second.workload_started is False
    assert second.stderr == b"second stderr"
    assert not (tmp_path / "nsjail.cfg").exists()
    assert not (tmp_path / _WORKLOAD_LAUNCHER_NAME).exists()


@pytest.mark.parametrize(
    ("error_code", "expected_exception"),
    [
        pytest.param(
            SandboxErrorCode.INFRASTRUCTURE_FAILURE,
            SandboxInfrastructureError,
            id="infrastructure-failure",
        ),
        pytest.param(
            SandboxErrorCode.WORKLOAD_FAILURE,
            PackageInstallError,
            id="package-failure",
        ),
    ],
)
@pytest.mark.anyio
async def test_package_install_preserves_structural_failure_attribution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error_code: SandboxErrorCode,
    expected_exception: type[Exception],
) -> None:
    service = SandboxService(cache_dir=str(tmp_path / "sandbox-cache"))
    monkeypatch.setattr(
        service, "_nsjail_executor", NsjailExecutor(cgroup_mount=tmp_path / "cgroup")
    )
    monkeypatch.setattr(
        service.nsjail_executor,
        "execute_install",
        AsyncMock(
            return_value=SandboxResult(
                success=False,
                error="synthetic install failure",
                error_code=error_code,
            )
        ),
    )

    with pytest.raises(expected_exception):
        await service._install_packages(
            tmp_path,
            ["synthetic-package==1.0.0"],
            "deadbeef",
        )


@pytest.mark.anyio
async def test_invoke_nsjail_offloads_file_prep_scan_and_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """nsjail invocation prep, log scan, and cleanup all run off the event loop."""
    loop_thread_id = threading.get_ident()
    observed: dict[str, tuple[int, str]] = {}
    real_temp = nsjail_protocol.tempfile.TemporaryFile
    real_write_text = Path.write_text
    real_chmod = Path.chmod
    real_scan = nsjail_protocol.scan_nsjail_log
    real_cleanup = nsjail_protocol._cleanup_executor_file

    def _record(stage: str) -> None:
        observed[stage] = (
            threading.get_ident(),
            threading.current_thread().name,
        )

    class _TrackedLogProxy:
        def __init__(self, inner: BinaryIO) -> None:
            self._inner = inner

        def fileno(self) -> int:
            return self._inner.fileno()

        def seek(self, offset: int, whence: int = 0) -> int:
            return self._inner.seek(offset, whence)

        def read(self, size: int = -1) -> bytes:
            return self._inner.read(size)

        def __iter__(self):
            return iter(self._inner)

        def close(self) -> None:
            _record("log_close")
            self._inner.close()

    def tracked_temp():
        _record("temp_file")
        return _TrackedLogProxy(cast(BinaryIO, real_temp()))

    def tracked_write_text(
        path: Path,
        data: str,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
    ) -> int:
        if path.name in {"nsjail.cfg", _WORKLOAD_LAUNCHER_NAME}:
            _record(f"write:{path.name}")
        return real_write_text(
            path, data, encoding=encoding, errors=errors, newline=newline
        )

    def tracked_chmod(path: Path, mode: int, *, follow_symlinks: bool = True) -> None:
        if path.name in {"nsjail.cfg", _WORKLOAD_LAUNCHER_NAME}:
            _record(f"chmod:{path.name}")
        real_chmod(path, mode, follow_symlinks=follow_symlinks)

    def tracked_scan(log: BinaryIO):
        _record("scan")
        return real_scan(log)

    def tracked_cleanup(path: Path) -> None:
        if path.name in {"nsjail.cfg", _WORKLOAD_LAUNCHER_NAME}:
            _record(f"cleanup:{path.name}")
        real_cleanup(path)

    class _FakeProcess:
        returncode = 0

    async def fake_spawn(*_args: object, **_kwargs: object) -> _FakeProcess:
        assert (tmp_path / "nsjail.cfg").is_file()
        assert (tmp_path / _WORKLOAD_LAUNCHER_NAME).is_file()
        return _FakeProcess()

    async def fake_communicate(
        *_args: object, **_kwargs: object
    ) -> tuple[bytes, bytes]:
        return b"out", _WORKLOAD_STARTED_MARKER + b"err"

    monkeypatch.setattr(nsjail_protocol.tempfile, "TemporaryFile", tracked_temp)
    monkeypatch.setattr(Path, "write_text", tracked_write_text)
    monkeypatch.setattr(Path, "chmod", tracked_chmod)
    monkeypatch.setattr(nsjail_protocol, "scan_nsjail_log", tracked_scan)
    monkeypatch.setattr(nsjail_protocol, "_cleanup_executor_file", tracked_cleanup)
    monkeypatch.setattr(nsjail_protocol.asyncio, "create_subprocess_exec", fake_spawn)
    monkeypatch.setattr(nsjail_protocol, "communicate_process_group", fake_communicate)

    completed = await invoke_nsjail(
        nsjail_path=tmp_path / "nsjail",
        job_dir=tmp_path,
        config_text="mode: ONCE",
        env={"A": "1"},
        timeout_seconds=5,
        timeout_message="timed out",
        workload_launcher_name=_WORKLOAD_LAUNCHER_NAME,
        workload_launcher_script=_WORKLOAD_LAUNCHER_SCRIPT,
        workload_started_marker=_WORKLOAD_STARTED_MARKER,
    )

    assert completed.returncode == 0
    assert completed.workload_started is True
    assert completed.stderr == b"err"
    assert not (tmp_path / "nsjail.cfg").exists()
    assert not (tmp_path / _WORKLOAD_LAUNCHER_NAME).exists()
    expected_stages = (
        "temp_file",
        f"write:{_WORKLOAD_LAUNCHER_NAME}",
        f"chmod:{_WORKLOAD_LAUNCHER_NAME}",
        "write:nsjail.cfg",
        "chmod:nsjail.cfg",
        "scan",
        "log_close",
        "cleanup:nsjail.cfg",
        f"cleanup:{_WORKLOAD_LAUNCHER_NAME}",
    )
    for stage in expected_stages:
        tid, name = observed[stage]
        assert tid != loop_thread_id, f"{stage} ran on event loop thread"
        assert name.startswith("tracecat-blocking-io")


@pytest.mark.anyio
async def test_invoke_nsjail_cancel_during_prep_closes_log_and_cleans_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation mid-prep joins the worker, closes log_file, and unlinks config."""
    prep_entered = threading.Event()
    release_prep = threading.Event()
    opened_logs: list[object] = []
    real_temp = nsjail_protocol.tempfile.TemporaryFile
    real_write_text = Path.write_text

    def capture_temp():
        handle = real_temp()
        opened_logs.append(handle)
        return handle

    def paused_write_text(
        path: Path,
        data: str,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
    ) -> int:
        if path.name == "nsjail.cfg":
            prep_entered.set()
            release_prep.wait(timeout=5)
        return real_write_text(
            path, data, encoding=encoding, errors=errors, newline=newline
        )

    monkeypatch.setattr(nsjail_protocol.tempfile, "TemporaryFile", capture_temp)
    monkeypatch.setattr(Path, "write_text", paused_write_text)

    task = asyncio.create_task(
        invoke_nsjail(
            nsjail_path=tmp_path / "nsjail",
            job_dir=tmp_path,
            config_text="mode: ONCE",
            env={},
            timeout_seconds=5,
            timeout_message="timed out",
            workload_launcher_name=_WORKLOAD_LAUNCHER_NAME,
            workload_launcher_script=_WORKLOAD_LAUNCHER_SCRIPT,
            workload_started_marker=_WORKLOAD_STARTED_MARKER,
        )
    )
    try:
        assert await asyncio.to_thread(prep_entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()

        release_prep.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release_prep.set()
        if not task.done():
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    assert len(opened_logs) == 1
    assert cast(io.BufferedIOBase, opened_logs[0]).closed is True
    assert not (tmp_path / "nsjail.cfg").exists()
    assert not (tmp_path / _WORKLOAD_LAUNCHER_NAME).exists()


@pytest.mark.anyio
async def test_invoke_nsjail_cancel_during_log_scan_joins_before_closing_log(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation during log scan waits for the scan thread before closing log_file."""
    scan_entered = threading.Event()
    release_scan = threading.Event()
    scan_saw_open_file: list[bool] = []
    real_scan = nsjail_protocol.scan_nsjail_log

    def paused_scan(log: BinaryIO):
        scan_entered.set()
        release_scan.wait(timeout=5)
        scan_saw_open_file.append(not log.closed)
        return real_scan(log)

    class _FakeProcess:
        returncode = 0

    async def fake_spawn(*_args: object, **_kwargs: object) -> _FakeProcess:
        return _FakeProcess()

    async def fake_communicate(
        *_args: object, **_kwargs: object
    ) -> tuple[bytes, bytes]:
        return b"", b""

    monkeypatch.setattr(nsjail_protocol, "scan_nsjail_log", paused_scan)
    monkeypatch.setattr(nsjail_protocol.asyncio, "create_subprocess_exec", fake_spawn)
    monkeypatch.setattr(nsjail_protocol, "communicate_process_group", fake_communicate)

    task = asyncio.create_task(
        invoke_nsjail(
            nsjail_path=tmp_path / "nsjail",
            job_dir=tmp_path,
            config_text="mode: ONCE",
            env={},
            timeout_seconds=5,
            timeout_message="timed out",
        )
    )
    try:
        assert await asyncio.to_thread(scan_entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()

        release_scan.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release_scan.set()
        if not task.done():
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    assert scan_saw_open_file == [True]
    assert not (tmp_path / "nsjail.cfg").exists()


@pytest.mark.parametrize("phase", ["execute", "action"])
@pytest.mark.anyio
async def test_nsjail_executor_decodes_result_envelope_off_event_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
) -> None:
    """NsjailExecutor decodes result.json on the dedicated offload pool."""
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    key = "output" if phase == "execute" else "result"
    (job_dir / "result.json").write_text(f'{{"success": true, "{key}": {{"k": 1}}}}')
    loop_thread_id = threading.get_ident()
    decode_threads: list[tuple[int, str]] = []
    real_decode = executor_module.decode_result_envelope

    def tracked_decode(*args: Any, **kwargs: Any):
        decode_threads.append((threading.get_ident(), threading.current_thread().name))
        return real_decode(*args, **kwargs)

    async def fake_invoke_nsjail(**_kwargs: object) -> NsjailCompletedProcess:
        return NsjailCompletedProcess(
            returncode=0,
            stdout=b"",
            stderr=b"",
            workload_started=True,
            nsjail_log=b"",
            nsjail_signaled=False,
        )

    monkeypatch.setattr(executor_module, "decode_result_envelope", tracked_decode)
    monkeypatch.setattr(executor_module, "invoke_nsjail", fake_invoke_nsjail)

    result = await _run_phase(tmp_path, job_dir, phase)

    assert result.success is True
    assert result.output == {"k": 1}
    assert len(decode_threads) == 1
    assert decode_threads[0][0] != loop_thread_id
    assert decode_threads[0][1].startswith("tracecat-blocking-io")


@pytest.mark.anyio
async def test_nsjail_executor_cancel_during_result_decode_rejoins_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling execute_action during result decode rejoins the reader thread."""
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    (job_dir / "result.json").write_text('{"success": true, "result": 1}')
    decode_entered = threading.Event()
    release_decode = threading.Event()
    decode_finished = threading.Event()
    real_decode = executor_module.decode_result_envelope

    def paused_decode(*args: Any, **kwargs: Any):
        decode_entered.set()
        release_decode.wait(timeout=5)
        try:
            return real_decode(*args, **kwargs)
        finally:
            decode_finished.set()

    async def fake_invoke_nsjail(**_kwargs: object) -> NsjailCompletedProcess:
        return NsjailCompletedProcess(
            returncode=0,
            stdout=b"",
            stderr=b"",
            workload_started=True,
            nsjail_log=b"",
            nsjail_signaled=False,
        )

    monkeypatch.setattr(executor_module, "decode_result_envelope", paused_decode)
    monkeypatch.setattr(executor_module, "invoke_nsjail", fake_invoke_nsjail)

    task = asyncio.create_task(_run_phase(tmp_path, job_dir, "action"))
    try:
        assert await asyncio.to_thread(decode_entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert not decode_finished.is_set()

        release_decode.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release_decode.set()
        if not task.done():
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    assert decode_finished.is_set()


@pytest.mark.parametrize("mode", ["cancel", "timeout"])
@pytest.mark.anyio
async def test_invoke_nsjail_stop_sends_sigterm_so_supervisor_reaps_child(
    tmp_path: Path,
    mode: str,
) -> None:
    """Cancelling or timing out invoke_nsjail lets nsjail reap its jailed child."""
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    child_pid_file = tmp_path / "child.pid"
    child_pid_tmp = tmp_path / "child.pid.tmp"
    reaped_marker = tmp_path / "reaped"

    fake_nsjail = tmp_path / "fake-nsjail"
    fake_nsjail.write_text(
        "\n".join(
            [
                f"#!{sys.executable}",
                "import os, signal, subprocess, sys, time",
                "from pathlib import Path",
                "child = subprocess.Popen(",
                "    [sys.executable, '-c', 'import time; time.sleep(10)'],",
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
        + "\n"
    )
    fake_nsjail.chmod(0o755)

    sibling = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import sys, time; time.sleep(0.15); sys.exit(42)",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    child_pid: int | None = None
    try:
        if mode == "cancel":
            task = asyncio.create_task(
                invoke_nsjail(
                    nsjail_path=fake_nsjail,
                    job_dir=job_dir,
                    config_text="mode: ONCE",
                    env={},
                    timeout_seconds=30.0,
                    timeout_message="timed out",
                )
            )
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not child_pid_file.exists():
                await asyncio.sleep(0.01)
            assert child_pid_file.exists(), "fake nsjail did not spawn child"
            child_pid = int(child_pid_file.read_text().strip())

            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(SandboxTimeoutError, match="timed out"):
                await invoke_nsjail(
                    nsjail_path=fake_nsjail,
                    job_dir=job_dir,
                    config_text="mode: ONCE",
                    env={},
                    timeout_seconds=1.5,
                    timeout_message="timed out",
                )
            assert child_pid_file.exists(), "fake nsjail did not spawn child"
            child_pid = int(child_pid_file.read_text().strip())

        assert reaped_marker.exists(), (
            "fake nsjail did not receive SIGTERM to reap child"
        )
        assert not (job_dir / "nsjail.cfg").exists()
        assert await sibling.wait() == 42

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail(f"out-of-session child {child_pid} survived")
    finally:
        if child_pid is not None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(child_pid, signal.SIGKILL)
        if sibling.returncode is None:
            sibling.kill()
            await sibling.wait()


@pytest.mark.anyio
async def test_invoke_nsjail_normal_exit_does_not_send_sigterm(
    tmp_path: Path,
) -> None:
    """Normal exit preserves exit code and never sends SIGTERM to nsjail."""
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    sigterm_marker = tmp_path / "got-sigterm"

    fake_nsjail = tmp_path / "fake-nsjail-normal"
    fake_nsjail.write_text(
        "\n".join(
            [
                f"#!{sys.executable}",
                "import signal, sys",
                "from pathlib import Path",
                "def on_sigterm(_signum, _frame):",
                f"    Path({str(sigterm_marker)!r}).write_text('sigterm')",
                "signal.signal(signal.SIGTERM, on_sigterm)",
                "sys.stdout.write('ok\\n')",
                "sys.stdout.flush()",
                "sys.exit(7)",
            ]
        )
        + "\n"
    )
    fake_nsjail.chmod(0o755)

    completed = await invoke_nsjail(
        nsjail_path=fake_nsjail,
        job_dir=job_dir,
        config_text="mode: ONCE",
        env={},
        timeout_seconds=5.0,
        timeout_message="timed out",
    )

    assert completed.returncode == 7
    assert completed.stdout == b"ok\n"
    assert completed.nsjail_signaled is False
    assert not sigterm_marker.exists()
