"""Host-side nsjail setup and launch attribution tests."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import io
import py_compile
import re
import threading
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
    _BAKED_MINIMAL_RUNNER_REL_PATH,
    _WORKLOAD_LAUNCHER_JAIL_PATH,
    _WORKLOAD_LAUNCHER_NAME,
    _WORKLOAD_LAUNCHER_REL_PATH,
    _WORKLOAD_LAUNCHER_SCRIPT,
    _WORKLOAD_STARTED_MARKER,
    ActionSandboxConfig,
    NsjailExecutor,
    _has_native_workload_launcher,
    has_valid_baked_minimal_runner,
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
async def test_invocation_marker_attributes_exit_255_with_native_launcher(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    expected_script: str,
    workload_started: bool,
    expected_code: SandboxErrorCode,
) -> None:
    """When the native C++ launcher is executable in rootfs, no Python shim is written."""
    launcher = tmp_path / "rootfs" / _WORKLOAD_LAUNCHER_REL_PATH
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_bytes(b"#!/bin/sh\n")
    launcher.chmod(0o755)

    job_dir = tmp_path / "job"
    job_dir.mkdir()

    async def fake_invoke_nsjail(**kwargs: object) -> NsjailCompletedProcess:
        config_text = cast(str, kwargs["config_text"])
        assert _WORKLOAD_LAUNCHER_JAIL_PATH in config_text
        assert _WORKLOAD_LAUNCHER_NAME not in config_text
        assert expected_script in config_text
        assert kwargs["workload_launcher_name"] is None
        assert kwargs["workload_launcher_script"] is None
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


def test_native_launcher_probe_caches_and_warns_once_on_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing or non-executable native launcher caches False and warns once per rootfs."""
    warnings: list[tuple[str, dict[str, Any]]] = []

    def record_warning(message: str, **kwargs: Any) -> None:
        warnings.append((message, kwargs))

    monkeypatch.setattr(executor_module.logger, "warning", record_warning)
    _has_native_workload_launcher.cache_clear()

    missing_rootfs = tmp_path / "missing-rootfs"
    assert _has_native_workload_launcher(missing_rootfs) is False
    assert _has_native_workload_launcher(missing_rootfs) is False
    assert len(warnings) == 1

    non_exec_rootfs = tmp_path / "non-exec-rootfs"
    non_exec = non_exec_rootfs / _WORKLOAD_LAUNCHER_REL_PATH
    non_exec.parent.mkdir(parents=True, exist_ok=True)
    non_exec.write_bytes(b"stub")
    non_exec.chmod(0o644)
    assert _has_native_workload_launcher(non_exec_rootfs) is False
    assert len(warnings) == 2

    valid_rootfs = tmp_path / "valid-rootfs"
    valid = valid_rootfs / _WORKLOAD_LAUNCHER_REL_PATH
    valid.parent.mkdir(parents=True, exist_ok=True)
    valid.write_bytes(b"stub")
    valid.chmod(0o755)
    assert _has_native_workload_launcher(valid_rootfs) is True
    assert len(warnings) == 2


def test_baked_minimal_runner_verification_and_header_fallbacks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Baked minimal_runner.pyc is accepted only on exact checked-hash header match."""
    warnings: list[tuple[str, dict[str, Any]]] = []

    def record_warning(message: str, **kwargs: Any) -> None:
        warnings.append((message, kwargs))

    monkeypatch.setattr(executor_module.logger, "warning", record_warning)
    has_valid_baked_minimal_runner.cache_clear()

    source = tmp_path / "minimal_runner.py"
    source.write_text("print('runner v1')\n", encoding="utf-8")

    # 1. Valid CHECKED_HASH .pyc matches and is cached.
    valid_rootfs = tmp_path / "valid-rootfs"
    valid_pyc = valid_rootfs / _BAKED_MINIMAL_RUNNER_REL_PATH
    valid_pyc.parent.mkdir(parents=True, exist_ok=True)
    py_compile.compile(
        str(source),
        cfile=str(valid_pyc),
        dfile="/usr/local/lib/tracecat/minimal_runner.py",
        doraise=True,
        invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH,
    )
    assert has_valid_baked_minimal_runner(valid_rootfs, source) is True
    assert has_valid_baked_minimal_runner(valid_rootfs, source) is True
    assert len(warnings) == 0

    # 2. Missing baked .pyc falls back and warns once.
    missing_rootfs = tmp_path / "missing-rootfs"
    assert has_valid_baked_minimal_runner(missing_rootfs, source) is False
    assert has_valid_baked_minimal_runner(missing_rootfs, source) is False
    assert len(warnings) == 1

    # 3. Mismatched Python magic number falls back.
    bad_magic_rootfs = tmp_path / "bad-magic-rootfs"
    bad_magic_pyc = bad_magic_rootfs / _BAKED_MINIMAL_RUNNER_REL_PATH
    bad_magic_pyc.parent.mkdir(parents=True, exist_ok=True)
    valid_bytes = valid_pyc.read_bytes()
    bad_magic_pyc.write_bytes(b"\x00\x00\x00\x00" + valid_bytes[4:])
    assert has_valid_baked_minimal_runner(bad_magic_rootfs, source) is False
    assert len(warnings) == 2

    # 4. Mismatched source hash (e.g. edited bind-mounted minimal_runner.py) falls back.
    edited_source = tmp_path / "minimal_runner_edited.py"
    edited_source.write_text("print('runner v2')\n", encoding="utf-8")
    assert has_valid_baked_minimal_runner(valid_rootfs, edited_source) is False
    assert len(warnings) == 3

    # 5. Timestamp-based .pyc (non-checked-hash) falls back.
    ts_rootfs = tmp_path / "timestamp-rootfs"
    ts_pyc = ts_rootfs / _BAKED_MINIMAL_RUNNER_REL_PATH
    ts_pyc.parent.mkdir(parents=True, exist_ok=True)
    py_compile.compile(
        str(source),
        cfile=str(ts_pyc),
        doraise=True,
        invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP,
    )
    assert has_valid_baked_minimal_runner(ts_rootfs, source) is False
    assert len(warnings) == 4

    # 6. Truncated header falls back.
    trunc_rootfs = tmp_path / "truncated-rootfs"
    trunc_pyc = trunc_rootfs / _BAKED_MINIMAL_RUNNER_REL_PATH
    trunc_pyc.parent.mkdir(parents=True, exist_ok=True)
    trunc_pyc.write_bytes(valid_bytes[:8])
    assert has_valid_baked_minimal_runner(trunc_rootfs, source) is False
    assert len(warnings) == 5


def test_dockerfile_shares_python_image_and_guards_launcher_and_baked_pyc() -> None:
    """Dockerfile aligns host/rootfs Python and bakes minimal_runner.pyc outside sandbox-rootfs."""
    repo_root = Path(__file__).resolve().parents[2]
    dockerfile = (repo_root / "Dockerfile").read_text(encoding="utf-8")
    py_version = (repo_root / ".python-version").read_text(encoding="utf-8").strip()

    assert f"ARG PYTHON_IMAGE=python:{py_version}-slim-bookworm" in dockerfile
    assert "FROM ${PYTHON_IMAGE} AS sandbox-rootfs" in dockerfile
    assert "FROM ${PYTHON_IMAGE} AS base" in dockerfile
    assert (
        "test -x /var/lib/tracecat/sandbox-rootfs/usr/local/bin/tracecat-workload-launcher"
        in dockerfile
    )
    assert "MAGIC_NUMBER" in dockerfile
    assert "PycInvalidationMode.CHECKED_HASH" in dockerfile

    # Ensure minimal_runner.py is NOT copied into the sandbox-rootfs stage itself,
    # which would bust base and uv sync caches on every runner edit.
    stage_match = re.search(
        r"FROM \$\{PYTHON_IMAGE\} AS sandbox-rootfs(?P<body>.*?)FROM \$\{PYTHON_IMAGE\} AS base",
        dockerfile,
        re.DOTALL,
    )
    assert stage_match is not None
    assert "minimal_runner.py" not in stage_match.group("body")
