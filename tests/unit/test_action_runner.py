"""Tests for the ActionRunner.

These tests cover tarball caching, cache key computation, and execution logic.
"""

from __future__ import annotations

import asyncio
import contextlib
import py_compile
import shutil
import tempfile
import threading
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import orjson
import pytest

from tracecat import config
from tracecat.auth.types import Role
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.dsl.common import create_default_execution_context
from tracecat.dsl.schemas import ActionStatement, RunActionInput, RunContext
from tracecat.executor import action_runner
from tracecat.executor.action_runner import ActionRunner
from tracecat.executor.enums import ExecutorBackendType
from tracecat.executor.registry_artifacts import compute_registry_artifact_cache_key
from tracecat.executor.schemas import (
    ActionImplementation,
    ExecutorActionErrorInfo,
    ResolvedContext,
)
from tracecat.executor.secret_preprocessors import SecretEnvProjection
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.registry.lock.types import RegistryLock
from tracecat.sandbox import utils as sandbox_utils
from tracecat.sandbox.exceptions import SandboxError, SandboxWorkloadError
from tracecat.sandbox.executor import (
    _BAKED_MINIMAL_RUNNER_REL_PATH,
    has_valid_baked_minimal_runner,
)
from tracecat.sandbox.types import SandboxErrorCode, SandboxResult


def _empty_secret_projection() -> SecretEnvProjection:
    """Return an empty secret projection for direct runner unit tests."""
    return SecretEnvProjection(env={}, mask_values=set())


@pytest.fixture
def delegated_cgroup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Provide cgroup metadata for tests that mock nsjail execution."""
    root = tmp_path / "cgroup"
    root.mkdir()
    (root / "cgroup.subtree_control").write_text("memory")
    (root / "cgroup.procs").touch()
    monkeypatch.setenv("TRACECAT__SANDBOX_CGROUP_PATH", str(root))
    return root


@pytest.fixture
def mock_role() -> Role:
    """Create a mock role for testing."""
    return Role(
        type="service",
        service_id="tracecat-executor",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        scopes=SERVICE_PRINCIPAL_SCOPES["tracecat-executor"],
    )


@pytest.fixture
def mock_run_action_input() -> RunActionInput:
    """Create a mock RunActionInput for testing."""
    wf_id = WorkflowUUID.new_uuid4()
    action_name = "core.http_request"
    return RunActionInput(
        task=ActionStatement(
            action=action_name,
            args={"url": "https://example.com"},
            ref="test_action",
        ),
        exec_context=create_default_execution_context(),
        run_context=RunContext(
            wf_id=wf_id,
            wf_exec_id=f"{wf_id.short()}/exec_test",
            wf_run_id=uuid.uuid4(),
            environment="test",
            logical_time=datetime.now(UTC),
        ),
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "test-version"},
            actions={action_name: "tracecat_registry"},
        ),
    )


@pytest.fixture
def temp_cache_dir():
    """Create a temporary cache directory."""
    with tempfile.TemporaryDirectory() as tmpdir:
        yield Path(tmpdir)


class TestActionRunner:
    """Tests for ActionRunner class."""

    @pytest.fixture(autouse=True)
    def resolve_setpriv(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Resolve setpriv on non-Linux developer machines.

        The direct runner command is Linux-only in production. These tests mock
        the spawn, so only the lookup has to succeed for the command to build.
        """
        real_which = shutil.which

        def which(cmd: str, *args, **kwargs) -> str | None:
            resolved = real_which(cmd, *args, **kwargs)
            if resolved is None and cmd == "setpriv":
                return "/usr/bin/setpriv"
            return resolved

        monkeypatch.setattr(action_runner.shutil, "which", which)

    @pytest.fixture(autouse=True)
    def mock_process_group_communication(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> AsyncMock:
        """Keep subprocess unit tests focused on ActionRunner behavior."""
        real_communication = action_runner.communicate_process_group

        async def communicate(
            process: asyncio.subprocess.Process | AsyncMock,
            *,
            input: bytes | None = None,  # noqa: A002
            timeout: float | None = None,
            terminate: Callable[[asyncio.subprocess.Process], Awaitable[None]]
            | None = None,
        ) -> tuple[bytes, bytes]:
            if isinstance(process, asyncio.subprocess.Process):
                return await real_communication(
                    process,
                    input=input,
                    timeout=timeout,
                    terminate=terminate,
                )
            stdout, stderr = await asyncio.wait_for(
                process.communicate(input=input),
                timeout=timeout,
            )
            assert stdout is not None
            assert stderr is not None
            return stdout, stderr

        communication = AsyncMock(side_effect=communicate)
        monkeypatch.setattr(
            action_runner,
            "communicate_process_group",
            communication,
        )
        return communication

    @pytest.mark.anyio
    async def test_execute_action_timeout(
        self,
        temp_cache_dir,
        mock_run_action_input,
        mock_role,
        mock_process_group_communication: AsyncMock,
    ):
        """Test that action execution respects timeout."""
        runner = ActionRunner(cache_dir=temp_cache_dir)

        # Create base cache dir
        base_dir = temp_cache_dir / "base"
        base_dir.mkdir()

        with (
            patch("tracecat.executor.action_runner.config") as mock_config,
            patch("asyncio.create_subprocess_exec") as mock_subprocess,
        ):
            mock_config.TRACECAT__EXECUTOR_CLIENT_TIMEOUT = 0.1
            mock_config.TRACECAT__EXECUTOR_SUBPROCESS_STARTUP_GRACE = 0
            mock_config.TRACECAT__EXECUTOR_BACKEND = ExecutorBackendType.DIRECT
            mock_config.TRACECAT__EXECUTOR_REGISTRY_CACHE_DIR = str(temp_cache_dir)

            # Create a mock process that hangs
            mock_proc = AsyncMock()
            mock_proc.returncode = None

            async def slow_communicate(input=None):  # noqa: A002
                await asyncio.sleep(10)  # Hang forever
                return b"", b""

            mock_proc.communicate = slow_communicate
            mock_proc.kill = MagicMock()
            mock_proc.wait = AsyncMock()
            mock_subprocess.return_value = mock_proc

            result = await runner._execute_direct(
                input=mock_run_action_input,
                role=mock_role,
                registry_paths=[base_dir],
                secret_projection=_empty_secret_projection(),
                timeout=0.1,
            )

            assert isinstance(result, ExecutorActionErrorInfo)
            assert result.type == "TimeoutError"
            mock_process_group_communication.assert_awaited_once()

    @pytest.mark.anyio
    async def test_cancelled_direct_action_kills_and_reaps_subprocess(
        self, temp_cache_dir, mock_run_action_input, mock_role
    ) -> None:
        """Cancellation propagates only after the direct child is reaped."""
        runner = ActionRunner(cache_dir=temp_cache_dir)
        base_dir = temp_cache_dir / "base"
        base_dir.mkdir()
        real_create_subprocess_exec = asyncio.create_subprocess_exec
        process_started = asyncio.Event()
        process: asyncio.subprocess.Process | None = None

        async def capture_subprocess(*args, **kwargs):
            nonlocal process
            process = await real_create_subprocess_exec(*args, **kwargs)
            process_started.set()
            return process

        with (
            patch.object(
                action_runner,
                "_direct_subprocess_command",
                return_value=["/bin/sleep", "30"],
            ),
            patch(
                "tracecat.executor.action_runner.asyncio.create_subprocess_exec",
                side_effect=capture_subprocess,
            ),
        ):
            execution = asyncio.create_task(
                runner._execute_direct(
                    input=mock_run_action_input,
                    role=mock_role,
                    registry_paths=[base_dir],
                    secret_projection=_empty_secret_projection(),
                    timeout=60.0,
                )
            )
            try:
                await process_started.wait()
                await asyncio.sleep(0)
                execution.cancel()

                with pytest.raises(asyncio.CancelledError):
                    await execution

                assert process is not None
                assert process.returncode is not None
            finally:
                if process is not None and process.returncode is None:
                    process.kill()
                    await process.wait()

    @pytest.mark.anyio
    async def test_execute_action_error_response(
        self, temp_cache_dir, mock_run_action_input, mock_role
    ):
        """Test handling of error response from subprocess."""
        runner = ActionRunner(cache_dir=temp_cache_dir)
        base_dir = temp_cache_dir / "base"
        base_dir.mkdir()

        import orjson

        error_response = orjson.dumps(
            {
                "success": False,
                "result": None,
                "error": {
                    "type": "ValueError",
                    "message": "Invalid input",
                    "action_name": "test_action",
                    "filename": "<subprocess>",
                    "function": "execute_action",
                },
            }
        )

        with patch("asyncio.create_subprocess_exec") as mock_subprocess:
            mock_proc = AsyncMock()
            mock_proc.returncode = 0
            mock_proc.communicate = AsyncMock(return_value=(error_response, b""))
            mock_subprocess.return_value = mock_proc

            result = await runner._execute_direct(
                input=mock_run_action_input,
                role=mock_role,
                registry_paths=[base_dir],
                secret_projection=_empty_secret_projection(),
                timeout=10.0,
            )

            assert isinstance(result, ExecutorActionErrorInfo)
            assert result.type == "ValueError"
            assert result.message == "Invalid input"

    @pytest.mark.anyio
    async def test_execute_action_sets_sdk_context_env(
        self,
        temp_cache_dir,
        mock_run_action_input,
        mock_role,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """Test direct subprocess execution sets SDK auth/context env vars."""
        monkeypatch.setenv("SENTRY_DSN", "https://public@example.com/1")
        monkeypatch.setattr(
            action_runner.config,
            "TRACECAT__ACTION_GATEWAY_SOCKET",
            "/var/run/tracecat/action-gateway.sock",
        )
        runner = ActionRunner(cache_dir=temp_cache_dir)
        base_dir = temp_cache_dir / "base"
        base_dir.mkdir()

        import orjson

        success_response = orjson.dumps({"success": True, "result": {"data": "test"}})
        captured_env: dict[str, str] = {}

        resolved_context = ResolvedContext(
            secrets={},
            variables={},
            action_impl=ActionImplementation(
                type="udf",
                action_name="core.table.search_rows",
                module="tracecat_registry.core.table",
                name="search_rows",
            ),
            evaluated_args={"table": "customers"},
            workspace_id=str(mock_role.workspace_id),
            workflow_id=str(mock_run_action_input.run_context.wf_id),
            run_id=str(mock_run_action_input.run_context.wf_run_id),
            executor_token="test-executor-token",
        )

        async def create_subprocess_exec_side_effect(*args, **kwargs):  # noqa: ARG001
            env = kwargs.get("env")
            assert isinstance(env, dict)
            captured_env.update(env)

            mock_proc = AsyncMock()
            mock_proc.returncode = 0
            mock_proc.communicate = AsyncMock(return_value=(success_response, b""))
            return mock_proc

        with patch(
            "asyncio.create_subprocess_exec",
            side_effect=create_subprocess_exec_side_effect,
        ):
            result = await runner._execute_direct(
                input=mock_run_action_input,
                role=mock_role,
                registry_paths=[base_dir],
                secret_projection=_empty_secret_projection(),
                timeout=10.0,
                resolved_context=resolved_context,
            )

        assert result == {"data": "test"}
        assert captured_env["TRACECAT__API_URL"] == config.TRACECAT__API_URL
        assert captured_env["TRACECAT__WORKSPACE_ID"] == resolved_context.workspace_id
        assert captured_env["TRACECAT__WORKFLOW_ID"] == resolved_context.workflow_id
        assert captured_env["TRACECAT__RUN_ID"] == resolved_context.run_id
        assert captured_env["TRACECAT__WF_EXEC_ID"] == str(
            mock_run_action_input.run_context.wf_exec_id
        )
        assert (
            captured_env["TRACECAT__ENVIRONMENT"]
            == mock_run_action_input.run_context.environment
        )
        assert captured_env["TRACECAT__EXECUTOR_TOKEN"] == "test-executor-token"
        assert "SENTRY_DSN" not in captured_env
        assert (
            captured_env["TRACECAT__ACTION_GATEWAY_SOCKET"]
            == "/var/run/tracecat/action-gateway.sock"
        )

    @pytest.mark.anyio
    async def test_sandbox_preserves_attested_executor_token(
        self,
        delegated_cgroup: Path,
        temp_cache_dir: Path,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        runner = ActionRunner(cache_dir=temp_cache_dir)
        base_dir = temp_cache_dir / "base"
        base_dir.mkdir()
        captured_env: dict[str, str] = {}
        resolved_context = ResolvedContext(
            action_impl=ActionImplementation(
                type="udf",
                action_name="core.table.search_rows",
                module="tracecat_registry.core.table",
                name="search_rows",
            ),
            evaluated_args={"table": "customers"},
            workspace_id=str(mock_role.workspace_id),
            workflow_id=str(mock_run_action_input.run_context.wf_id),
            run_id=str(mock_run_action_input.run_context.wf_run_id),
            executor_token="attested-executor-token",
        )

        async def execute_action(
            _executor: action_runner.NsjailExecutor,
            _job_dir: Path,
            sandbox_config: action_runner.ActionSandboxConfig,
        ) -> SandboxResult:
            assert _executor.cgroup_mount == delegated_cgroup
            captured_env.update(sandbox_config.env_vars)
            return SandboxResult(success=True, output={"data": "test"})

        monkeypatch.setattr(
            action_runner.NsjailExecutor,
            "execute_action",
            execute_action,
        )

        result = await runner._execute_sandboxed(
            input=mock_run_action_input,
            role=mock_role,
            registry_paths=[base_dir],
            secret_projection=_empty_secret_projection(),
            resolved_context=resolved_context,
        )

        assert result == {"data": "test"}
        assert (
            captured_env["TRACECAT__EXECUTOR_TOKEN"] == resolved_context.executor_token
        )

    @pytest.mark.anyio
    async def test_direct_action_times_function_call_with_subprocess_backstop(
        self,
        temp_cache_dir: Path,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        runner = ActionRunner(cache_dir=temp_cache_dir)
        base_dir = temp_cache_dir / "base"
        base_dir.mkdir()
        monkeypatch.setattr(
            action_runner.config, "TRACECAT__EXECUTOR_SUBPROCESS_STARTUP_GRACE", 60.0
        )
        captured: dict[str, Any] = {}

        async def communicate(
            _process: object,
            *,
            input: bytes | None = None,  # noqa: A002
            timeout: float | None = None,
            terminate: object = None,
        ) -> tuple[bytes, bytes]:
            captured["payload"] = orjson.loads(input or b"{}")
            captured["timeout"] = timeout
            return orjson.dumps({"success": True, "result": "ok"}), b""

        monkeypatch.setattr(action_runner, "communicate_process_group", communicate)
        with patch("asyncio.create_subprocess_exec") as mock_subprocess:
            mock_proc = AsyncMock()
            mock_proc.returncode = 0
            mock_subprocess.return_value = mock_proc

            result = await runner._execute_direct(
                input=mock_run_action_input,
                role=mock_role,
                registry_paths=[base_dir],
                secret_projection=_empty_secret_projection(),
                timeout=900.0,
            )

        assert result == "ok"
        assert captured["payload"]["timeout_seconds"] == 900.0
        assert captured["timeout"] == 960.0

    @pytest.mark.anyio
    async def test_backstop_kill_says_action_did_not_stop_at_its_timeout(
        self,
        temp_cache_dir: Path,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A subprocess killed by the backstop reports that it outlived its timeout."""
        runner = ActionRunner(cache_dir=temp_cache_dir)
        base_dir = temp_cache_dir / "base"
        base_dir.mkdir()
        monkeypatch.setattr(
            action_runner.config, "TRACECAT__EXECUTOR_SUBPROCESS_STARTUP_GRACE", 60.0
        )

        async def communicate(*_args: object, **_kwargs: object) -> tuple[bytes, bytes]:
            raise TimeoutError

        monkeypatch.setattr(action_runner, "communicate_process_group", communicate)
        with patch("asyncio.create_subprocess_exec") as mock_subprocess:
            mock_subprocess.return_value = AsyncMock()

            result = await runner._execute_direct(
                input=mock_run_action_input,
                role=mock_role,
                registry_paths=[base_dir],
                secret_projection=_empty_secret_projection(),
                timeout=5.0,
            )

        assert isinstance(result, ExecutorActionErrorInfo)
        assert result.type == "TimeoutError"
        assert result.message == (
            "Action did not stop at its 5s timeout and was killed by the "
            "executor's backstop after 65s"
        )

    @pytest.mark.anyio
    async def test_sandbox_action_times_function_call_with_jail_backstop(
        self,
        delegated_cgroup: Path,
        temp_cache_dir: Path,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        runner = ActionRunner(cache_dir=temp_cache_dir)
        base_dir = temp_cache_dir / "base"
        base_dir.mkdir()
        monkeypatch.setattr(
            action_runner.config, "TRACECAT__EXECUTOR_SUBPROCESS_STARTUP_GRACE", 60.0
        )
        captured: dict[str, Any] = {}

        async def execute_action(
            _executor: action_runner.NsjailExecutor,
            job_dir: Path,
            sandbox_config: action_runner.ActionSandboxConfig,
        ) -> SandboxResult:
            captured["payload"] = orjson.loads((job_dir / "input.json").read_bytes())
            captured["config"] = sandbox_config
            return SandboxResult(success=True, output="ok")

        monkeypatch.setattr(
            action_runner.NsjailExecutor, "execute_action", execute_action
        )

        result = await runner._execute_sandboxed(
            input=mock_run_action_input,
            role=mock_role,
            registry_paths=[base_dir],
            secret_projection=_empty_secret_projection(),
            resolved_context=ResolvedContext(
                action_impl=ActionImplementation(
                    type="udf",
                    action_name="core.transform.reshape",
                    module="tracecat_registry.core.transform",
                    name="reshape",
                ),
                evaluated_args={},
                workspace_id=str(mock_role.workspace_id),
                workflow_id=str(mock_run_action_input.run_context.wf_id),
                run_id=str(mock_run_action_input.run_context.wf_run_id),
                executor_token="attested-executor-token",
            ),
            timeout=900.0,
        )

        assert result == "ok"
        assert captured["payload"]["timeout_seconds"] == 900.0
        assert captured["config"].timeout_seconds == 960.0
        assert captured["config"].resources.timeout_seconds == 960

    @pytest.mark.anyio
    async def test_sandbox_infrastructure_result_raises_typed_error(
        self,
        delegated_cgroup: Path,
        temp_cache_dir: Path,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A missing sandbox result remains distinct from user action output."""
        runner = ActionRunner(cache_dir=temp_cache_dir)
        base_dir = temp_cache_dir / "base"
        base_dir.mkdir()
        resolved_context = ResolvedContext(
            action_impl=ActionImplementation(
                type="udf",
                action_name="core.http_request",
                module="tracecat_registry.core.http",
                name="http_request",
            ),
            evaluated_args={},
            workspace_id=str(mock_role.workspace_id),
            workflow_id=str(mock_run_action_input.run_context.wf_id),
            run_id=str(mock_run_action_input.run_context.wf_run_id),
            executor_token="synthetic-executor-token",
        )

        async def execute_action(
            _executor: action_runner.NsjailExecutor,
            _job_dir: Path,
            _sandbox_config: action_runner.ActionSandboxConfig,
        ) -> SandboxResult:
            return SandboxResult(
                success=False,
                error="synthetic nsjail diagnostic",
                error_code=SandboxErrorCode.INFRASTRUCTURE_FAILURE,
                exit_code=255,
            )

        monkeypatch.setattr(
            action_runner.NsjailExecutor,
            "execute_action",
            execute_action,
        )

        with pytest.raises(SandboxError, match="infrastructure failed"):
            await runner._execute_sandboxed(
                input=mock_run_action_input,
                role=mock_role,
                registry_paths=[base_dir],
                secret_projection=_empty_secret_projection(),
                resolved_context=resolved_context,
            )

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        "error_code",
        [
            SandboxErrorCode.RESOURCE_LIMIT_EXCEEDED,
            SandboxErrorCode.POLICY_VIOLATION,
            SandboxErrorCode.WORKLOAD_FAILURE,
        ],
    )
    async def test_sandbox_workload_result_raises_typed_user_error(
        self,
        delegated_cgroup: Path,
        temp_cache_dir: Path,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        monkeypatch: pytest.MonkeyPatch,
        error_code: SandboxErrorCode,
    ) -> None:
        runner = ActionRunner(cache_dir=temp_cache_dir)
        base_dir = temp_cache_dir / "base"
        base_dir.mkdir()
        resolved_context = ResolvedContext(
            action_impl=ActionImplementation(
                type="udf",
                action_name="core.http_request",
                module="tracecat_registry.core.http",
                name="http_request",
            ),
            evaluated_args={},
            workspace_id=str(mock_role.workspace_id),
            workflow_id=str(mock_run_action_input.run_context.wf_id),
            run_id=str(mock_run_action_input.run_context.wf_run_id),
            executor_token="synthetic-executor-token",
        )

        async def execute_action(
            _executor: action_runner.NsjailExecutor,
            _job_dir: Path,
            _sandbox_config: action_runner.ActionSandboxConfig,
        ) -> SandboxResult:
            return SandboxResult(
                success=False,
                error="synthetic workload diagnostic",
                error_code=error_code,
                exit_code=1,
            )

        monkeypatch.setattr(
            action_runner.NsjailExecutor,
            "execute_action",
            execute_action,
        )

        with pytest.raises(SandboxWorkloadError) as exc_info:
            await runner._execute_sandboxed(
                input=mock_run_action_input,
                role=mock_role,
                registry_paths=[base_dir],
                secret_projection=_empty_secret_projection(),
                resolved_context=resolved_context,
            )

        assert exc_info.value.error_code is error_code

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("error_code", "expect_stderr"),
        [
            (SandboxErrorCode.WORKLOAD_FAILURE, True),
            (SandboxErrorCode.TIMEOUT, True),
            (SandboxErrorCode.RESOURCE_LIMIT_EXCEEDED, False),
        ],
    )
    async def test_sandbox_workload_error_message_carries_masked_stderr_tail(
        self,
        delegated_cgroup: Path,
        temp_cache_dir: Path,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        monkeypatch: pytest.MonkeyPatch,
        error_code: SandboxErrorCode,
        expect_stderr: bool,
    ) -> None:
        runner = ActionRunner(cache_dir=temp_cache_dir)
        base_dir = temp_cache_dir / "base"
        base_dir.mkdir()
        resolved_context = ResolvedContext(
            action_impl=ActionImplementation(
                type="udf",
                action_name="core.http_request",
                module="tracecat_registry.core.http",
                name="http_request",
            ),
            evaluated_args={},
            workspace_id=str(mock_role.workspace_id),
            workflow_id=str(mock_run_action_input.run_context.wf_id),
            run_id=str(mock_run_action_input.run_context.wf_run_id),
            executor_token="synthetic-executor-token",
        )
        secret = "synthetic-smtp-password"
        stderr = (
            "[I][2026-01-01T00:00:00+0000] Mount: '/host/job' -> '/work'\n"
            f"connecting with {secret}\n"
            "TypeError: Type is not JSON serializable: coroutine\n"
            "sys:1: RuntimeWarning: coroutine 'call_api' was never awaited\n"
        )

        async def execute_action(
            _executor: action_runner.NsjailExecutor,
            _job_dir: Path,
            _sandbox_config: action_runner.ActionSandboxConfig,
        ) -> SandboxResult:
            return SandboxResult(
                success=False,
                error="synthetic workload diagnostic",
                error_code=error_code,
                stderr=stderr,
                exit_code=1,
            )

        monkeypatch.setattr(
            action_runner.NsjailExecutor,
            "execute_action",
            execute_action,
        )

        with pytest.raises(SandboxWorkloadError) as exc_info:
            await runner._execute_sandboxed(
                input=mock_run_action_input,
                role=mock_role,
                registry_paths=[base_dir],
                secret_projection=SecretEnvProjection(env={}, mask_values={secret}),
                resolved_context=resolved_context,
            )

        message = str(exc_info.value)
        assert secret not in message
        assert "/host/job" not in message
        if expect_stderr:
            assert "coroutine 'call_api' was never awaited" in message
        else:
            assert "coroutine" not in message

    @pytest.mark.anyio
    async def test_execute_action_disables_new_privileges_for_direct_subprocess(
        self,
        temp_cache_dir,
        mock_run_action_input,
        mock_role,
        mock_process_group_communication: AsyncMock,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """Test direct execution supervises the action and drops privileges."""
        runner = ActionRunner(cache_dir=temp_cache_dir)
        base_dir = temp_cache_dir / "base"
        base_dir.mkdir()

        import orjson

        success_response = orjson.dumps({"success": True, "result": {"data": "test"}})
        captured_args: list[str] = []

        async def create_subprocess_exec_side_effect(*args, **kwargs):  # noqa: ARG001
            captured_args[:] = list(args)

            mock_proc = AsyncMock()
            mock_proc.returncode = 0
            mock_proc.communicate = AsyncMock(return_value=(success_response, b""))
            return mock_proc

        monkeypatch.setattr(
            action_runner.shutil,
            "which",
            lambda name: "/usr/bin/setpriv" if name == "setpriv" else None,
        )

        with patch(
            "asyncio.create_subprocess_exec",
            side_effect=create_subprocess_exec_side_effect,
        ):
            result = await runner._execute_direct(
                input=mock_run_action_input,
                role=mock_role,
                registry_paths=[base_dir],
                secret_projection=_empty_secret_projection(),
                timeout=10.0,
            )

        assert result == {"data": "test"}
        assert captured_args[:4] == [
            "/usr/bin/setpriv",
            "--no-new-privs",
            "--inh-caps=-all",
            "--ambient-caps=-all",
        ]
        assert captured_args[-5] == action_runner.sys.executable
        assert captured_args[-4] == "-I"
        assert captured_args[-3].endswith("process_supervisor.py")
        assert captured_args[-2] == action_runner.sys.executable
        assert captured_args[-1].endswith("minimal_runner.py")
        communication_call = mock_process_group_communication.await_args
        assert communication_call is not None
        assert (
            communication_call.kwargs["terminate"]
            is action_runner.terminate_supervised_process
        )

    @pytest.mark.anyio
    async def test_execute_action_invalid_json_response(
        self,
        temp_cache_dir,
        mock_run_action_input,
        mock_role,
        monkeypatch: pytest.MonkeyPatch,
    ):
        canary = "SYNTHETIC_SECRET_CARRIER_92"
        recorded: list[dict[str, object]] = []
        monkeypatch.setattr(
            action_runner.logger,
            "error",
            lambda _message, **kwargs: recorded.append(kwargs),
        )
        runner = ActionRunner(cache_dir=temp_cache_dir)
        base_dir = temp_cache_dir / "base"
        base_dir.mkdir()

        with patch("asyncio.create_subprocess_exec") as mock_subprocess:
            mock_proc = AsyncMock()
            mock_proc.returncode = 0
            stdout = b"A" * 490 + canary.encode() + b"{"
            mock_proc.communicate = AsyncMock(return_value=(stdout, b""))
            mock_subprocess.return_value = mock_proc

            result = await runner._execute_direct(
                input=mock_run_action_input,
                role=mock_role,
                registry_paths=[base_dir],
                secret_projection=_empty_secret_projection(),
                timeout=10.0,
            )

            assert isinstance(result, ExecutorActionErrorInfo)
            assert result.type == "ProtocolError"
            assert canary not in result.message
            assert recorded
            assert canary not in repr(recorded)
            assert recorded[0]["stdout_bytes"] == len(stdout)
            assert isinstance(recorded[0]["parser_position"], int)

    @pytest.mark.anyio
    async def test_execute_action_omits_stderr_on_subprocess_crash(
        self,
        temp_cache_dir,
        mock_run_action_input,
        mock_role,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        secret = "SYNTHETIC-LINE-ONE\nSYNTHETIC-LINE-TWO"
        stderr = repr(secret).encode()
        recorded: list[dict[str, object]] = []
        monkeypatch.setattr(
            action_runner.logger,
            "error",
            lambda _message, **kwargs: recorded.append(kwargs),
        )
        runner = ActionRunner(cache_dir=temp_cache_dir)
        base_dir = temp_cache_dir / "base"
        base_dir.mkdir()

        with patch("asyncio.create_subprocess_exec") as mock_subprocess:
            mock_proc = AsyncMock()
            mock_proc.returncode = 17
            mock_proc.communicate = AsyncMock(return_value=(b"", stderr))
            mock_subprocess.return_value = mock_proc

            result = await runner._execute_direct(
                input=mock_run_action_input,
                role=mock_role,
                registry_paths=[base_dir],
                secret_projection=SecretEnvProjection(
                    env={},
                    mask_values={secret},
                ),
                timeout=10.0,
            )

        assert isinstance(result, ExecutorActionErrorInfo)
        assert result.type == "SubprocessError"
        assert result.message == "Subprocess exited with code 17"
        assert recorded == [
            {
                "action": mock_run_action_input.task.action,
                "returncode": 17,
                "stderr_bytes": len(stderr),
            }
        ]
        assert "SYNTHETIC-LINE-TWO" not in repr(recorded)

    @pytest.mark.anyio
    async def test_execute_action_holds_registry_lease_for_whole_subprocess(
        self,
        temp_cache_dir: Path,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The artifact stays pinned until the action subprocess has exited."""
        runner = ActionRunner(cache_dir=temp_cache_dir)
        artifact_uri = "s3://bucket/execute.tar.gz"
        cache_key = compute_registry_artifact_cache_key(artifact_uri)
        entry_dir = runner.registry_artifacts._paths_for(cache_key).tarball_target_dir
        entry_dir.mkdir(parents=True)
        await runner.registry_artifacts.ensure_swept()

        monkeypatch.setattr(
            action_runner.config,
            "TRACECAT__EXECUTOR_BACKEND",
            ExecutorBackendType.DIRECT,
        )

        success_response = orjson.dumps({"success": True, "result": {"data": "test"}})
        refcounts: list[int] = []
        registry_paths: list[str] = []

        resolved_context = ResolvedContext(
            action_impl=ActionImplementation(
                type="udf",
                action_name="core.table.search_rows",
                module="tracecat_registry.core.table",
                name="search_rows",
            ),
            evaluated_args={"table": "customers"},
            workspace_id=str(mock_role.workspace_id),
            workflow_id=str(mock_run_action_input.run_context.wf_id),
            run_id=str(mock_run_action_input.run_context.wf_run_id),
            executor_token="test-executor-token",
            secret_projection=_empty_secret_projection(),
        )

        async def create_subprocess_exec_side_effect(*args, **kwargs):  # noqa: ARG001
            refcounts.append(runner.registry_artifacts._refcount(cache_key))
            env = kwargs.get("env")
            assert isinstance(env, dict)
            registry_paths.append(env["PYTHONPATH"])

            mock_proc = AsyncMock()
            mock_proc.returncode = 0
            mock_proc.communicate = AsyncMock(return_value=(success_response, b""))
            return mock_proc

        with (
            patch(
                "asyncio.create_subprocess_exec",
                side_effect=create_subprocess_exec_side_effect,
            ),
            patch.object(
                runner.registry_artifacts,
                "_scan_cache_snapshot",
                side_effect=AssertionError(
                    "warm direct actions must not scan the cache"
                ),
            ),
        ):
            for _ in range(3):
                result = await runner.execute_action(
                    input=mock_run_action_input,
                    role=mock_role,
                    resolved_context=resolved_context,
                    artifact_uris=[artifact_uri],
                    timeout=10.0,
                )
                assert result == {"data": "test"}
        assert refcounts == [1, 1, 1]
        assert registry_paths[0].startswith(str(entry_dir))
        assert runner.registry_artifacts._refcount(cache_key) == 0

    @pytest.mark.anyio
    async def test_cancelled_action_reaps_child_before_releasing_mounted_artifact(
        self,
        temp_cache_dir: Path,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Protect the subprocess-to-cache ownership boundary on cancellation.

        Cancellation must kill and reap the action before dropping its registry
        pin; only then may final release unmount the artifact. This prevents a
        child from importing through a reclaimed mount while still retaining
        the reusable SquashFS image for the next action.
        """
        runner = ActionRunner(cache_dir=temp_cache_dir)
        cache = runner.registry_artifacts
        artifact_uri = "s3://bucket/cancelled-action.squashfs"
        cache_key = compute_registry_artifact_cache_key(artifact_uri)
        paths = cache._paths_for(cache_key)
        paths.entry_dir.mkdir(parents=True)
        paths.squashfs_image_path.write_bytes(b"squashfs")
        paths.squashfs_mount_dir.mkdir()
        (paths.squashfs_mount_dir / "module.py").write_text("VALUE = 1")
        mounted = {paths.squashfs_mount_dir}

        monkeypatch.setattr(
            action_runner.config,
            "TRACECAT__EXECUTOR_BACKEND",
            ExecutorBackendType.DIRECT,
        )

        resolved_context = ResolvedContext(
            action_impl=ActionImplementation(
                type="udf",
                action_name="core.table.search_rows",
                module="tracecat_registry.core.table",
                name="search_rows",
            ),
            evaluated_args={"table": "customers"},
            workspace_id=str(mock_role.workspace_id),
            workflow_id=str(mock_run_action_input.run_context.wf_id),
            run_id=str(mock_run_action_input.run_context.wf_run_id),
            executor_token="test-executor-token",
            secret_projection=_empty_secret_projection(),
        )

        real_create_subprocess_exec = asyncio.create_subprocess_exec
        real_terminate = sandbox_utils.terminate_supervised_process
        process_started = asyncio.Event()
        termination_started = asyncio.Event()
        finish_termination = asyncio.Event()
        process: asyncio.subprocess.Process | None = None
        reaped_before_unmount: list[bool] = []

        async def capture_subprocess(*args, **kwargs):
            nonlocal process
            process = await real_create_subprocess_exec(*args, **kwargs)
            process_started.set()
            return process

        async def controlled_termination(
            requested_process: asyncio.subprocess.Process,
        ) -> None:
            termination_started.set()
            await finish_termination.wait()
            await real_terminate(requested_process)

        async def release_mount(mount_dir: Path) -> bool:
            reaped_before_unmount.append(
                process is not None and process.returncode is not None
            )
            mounted.discard(mount_dir)
            return True

        with (
            patch(
                "tracecat.executor.registry_artifact_mounts.is_mount",
                lambda path: path in mounted,
            ),
            patch.object(
                action_runner,
                "_direct_subprocess_command",
                return_value=["/bin/sleep", "30"],
            ),
            patch(
                "tracecat.executor.action_runner.asyncio.create_subprocess_exec",
                side_effect=capture_subprocess,
            ),
            patch.object(
                action_runner,
                "terminate_supervised_process",
                side_effect=controlled_termination,
            ),
            patch.object(cache, "_unmount", side_effect=release_mount),
        ):
            execution = asyncio.create_task(
                runner.execute_action(
                    input=mock_run_action_input,
                    role=mock_role,
                    resolved_context=resolved_context,
                    artifact_uris=[artifact_uri],
                    timeout=60.0,
                )
            )
            try:
                await asyncio.wait_for(process_started.wait(), timeout=5)
                assert cache._refcount(cache_key) == 1
                execution.cancel()
                await termination_started.wait()

                execution.cancel()
                await asyncio.sleep(0)
                assert not execution.done()
                assert cache._refcount(cache_key) == 1
                assert paths.squashfs_mount_dir in mounted

                finish_termination.set()
                with pytest.raises(asyncio.CancelledError):
                    await execution
            finally:
                finish_termination.set()
                if not execution.done():
                    execution.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await execution
                if process is not None and process.returncode is None:
                    process.kill()
                    await process.wait()

        assert process is not None
        assert process.returncode is not None
        assert reaped_before_unmount == [True]
        assert cache._refcount(cache_key) == 0
        assert paths.squashfs_mount_dir not in mounted
        assert paths.squashfs_image_path.is_file()

    @pytest.mark.anyio
    async def test_sandbox_prep_and_cleanup_run_off_event_loop(
        self,
        temp_cache_dir: Path,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        delegated_cgroup: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Sandbox prep and rmtree cleanup execute on the dedicated offload pool."""
        del delegated_cgroup
        runner = ActionRunner(cache_dir=temp_cache_dir)
        loop_thread_id = threading.get_ident()
        observed_threads: dict[str, tuple[int, str]] = {}
        seen_job_dirs: list[Path] = []

        real_to_json = action_runner.to_json
        real_rmtree = action_runner.shutil.rmtree

        def tracked_to_json(data: Any) -> bytes:
            observed_threads["to_json"] = (
                threading.get_ident(),
                threading.current_thread().name,
            )
            return real_to_json(data)

        def tracked_rmtree(path: Any, *args: Any, **kwargs: Any) -> None:
            observed_threads["rmtree"] = (
                threading.get_ident(),
                threading.current_thread().name,
            )
            real_rmtree(path, *args, **kwargs)

        async def fake_execute_action(
            _self: action_runner.NsjailExecutor,
            job_dir: Path,
            _config: action_runner.ActionSandboxConfig,
        ) -> SandboxResult:
            seen_job_dirs.append(job_dir)
            assert (job_dir / "input.json").is_file()
            assert (job_dir / "minimal_runner.py").is_file()
            return SandboxResult(success=True, output={"ok": True})

        monkeypatch.setattr(action_runner, "to_json", tracked_to_json)
        monkeypatch.setattr(action_runner.shutil, "rmtree", tracked_rmtree)
        monkeypatch.setattr(
            action_runner.NsjailExecutor, "execute_action", fake_execute_action
        )

        resolved_context = ResolvedContext(
            action_impl=ActionImplementation(
                type="udf",
                action_name="core.http_request",
                module="tracecat_registry.core.http",
                name="http_request",
            ),
            evaluated_args={"url": "https://example.com"},
            workspace_id=str(mock_role.workspace_id),
            workflow_id=str(mock_run_action_input.run_context.wf_id),
            run_id=str(mock_run_action_input.run_context.wf_run_id),
            executor_token="token",
        )

        result = await runner._execute_sandboxed(
            input=mock_run_action_input,
            role=mock_role,
            registry_paths=[],
            secret_projection=_empty_secret_projection(),
            resolved_context=resolved_context,
        )

        assert result == {"ok": True}
        assert len(seen_job_dirs) == 1
        assert not seen_job_dirs[0].exists()
        for phase in ("to_json", "rmtree"):
            tid, name = observed_threads[phase]
            assert tid != loop_thread_id
            assert name.startswith("tracecat-blocking-io")

    @pytest.mark.anyio
    async def test_sandbox_cancel_during_prep_still_cleans_up_job_dir(
        self,
        temp_cache_dir: Path,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        delegated_cgroup: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Cancellation mid-prep joins prep and deletes the job dir (no leaked secrets)."""
        del delegated_cgroup
        runner = ActionRunner(cache_dir=temp_cache_dir)
        prep_entered = threading.Event()
        release_prep = threading.Event()
        created_dirs: list[Path] = []
        real_mkdtemp = action_runner.tempfile.mkdtemp
        real_copy2 = action_runner.shutil.copy2

        def tracked_mkdtemp(*args: Any, **kwargs: Any) -> str:
            path = real_mkdtemp(*args, **kwargs)
            created_dirs.append(Path(path))
            return path

        def paused_copy2(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
            prep_entered.set()
            release_prep.wait(timeout=5)
            return real_copy2(src, dst, *args, **kwargs)

        monkeypatch.setattr(action_runner.tempfile, "mkdtemp", tracked_mkdtemp)
        monkeypatch.setattr(action_runner.shutil, "copy2", paused_copy2)

        resolved_context = ResolvedContext(
            action_impl=ActionImplementation(
                type="udf",
                action_name="core.http_request",
                module="tracecat_registry.core.http",
                name="http_request",
            ),
            evaluated_args={"url": "https://example.com"},
            workspace_id=str(mock_role.workspace_id),
            workflow_id=str(mock_run_action_input.run_context.wf_id),
            run_id=str(mock_run_action_input.run_context.wf_run_id),
            executor_token="token",
        )

        task = asyncio.create_task(
            runner._execute_sandboxed(
                input=mock_run_action_input,
                role=mock_role,
                registry_paths=[],
                secret_projection=_empty_secret_projection(),
                resolved_context=resolved_context,
            )
        )
        try:
            assert await asyncio.to_thread(prep_entered.wait, 5)
            task.cancel()
            await asyncio.sleep(0)
            # Prep thread is still paused; cancellation must rejoin it first.
            assert not task.done()
            assert created_dirs and created_dirs[0].exists()

            release_prep.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release_prep.set()
            if not task.done():
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

        assert len(created_dirs) == 1
        assert not created_dirs[0].exists()

    @pytest.mark.anyio
    async def test_sandbox_repeated_cancel_during_cleanup_still_removes_job_dir(
        self,
        temp_cache_dir: Path,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        delegated_cgroup: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Repeated cancellation during rmtree still completes cleanup before unwinding."""
        del delegated_cgroup
        runner = ActionRunner(cache_dir=temp_cache_dir)
        cleanup_entered = threading.Event()
        release_cleanup = threading.Event()
        execute_entered = asyncio.Event()
        seen_job_dirs: list[Path] = []
        real_rmtree = action_runner.shutil.rmtree

        def paused_rmtree(path: Any, *args: Any, **kwargs: Any) -> None:
            cleanup_entered.set()
            release_cleanup.wait(timeout=5)
            real_rmtree(path, *args, **kwargs)

        async def failing_execute_action(
            _self: action_runner.NsjailExecutor,
            job_dir: Path,
            _config: action_runner.ActionSandboxConfig,
        ) -> SandboxResult:
            seen_job_dirs.append(job_dir)
            execute_entered.set()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        monkeypatch.setattr(action_runner.shutil, "rmtree", paused_rmtree)
        monkeypatch.setattr(
            action_runner.NsjailExecutor, "execute_action", failing_execute_action
        )

        resolved_context = ResolvedContext(
            action_impl=ActionImplementation(
                type="udf",
                action_name="core.http_request",
                module="tracecat_registry.core.http",
                name="http_request",
            ),
            evaluated_args={"url": "https://example.com"},
            workspace_id=str(mock_role.workspace_id),
            workflow_id=str(mock_run_action_input.run_context.wf_id),
            run_id=str(mock_run_action_input.run_context.wf_run_id),
            executor_token="token",
        )

        task = asyncio.create_task(
            runner._execute_sandboxed(
                input=mock_run_action_input,
                role=mock_role,
                registry_paths=[],
                secret_projection=_empty_secret_projection(),
                resolved_context=resolved_context,
            )
        )
        try:
            await asyncio.wait_for(execute_entered.wait(), timeout=5)
            task.cancel()
            assert await asyncio.to_thread(cleanup_entered.wait, 5)
            # Deliver a second cancel while cleanup is running on the worker thread.
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()

            release_cleanup.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release_cleanup.set()
            if not task.done():
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

        assert len(seen_job_dirs) == 1
        assert not seen_job_dirs[0].exists()

    @pytest.mark.anyio
    async def test_direct_action_offloads_input_serialize_and_stdout_parse(
        self,
        temp_cache_dir: Path,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Direct mode offloads payload JSON encoding and stdout JSON decoding."""
        runner = ActionRunner(cache_dir=temp_cache_dir)
        base_dir = temp_cache_dir / "base"
        base_dir.mkdir()
        loop_thread_id = threading.get_ident()
        thread_ids: dict[str, int] = {}

        real_to_json = action_runner.to_json
        real_orjson_loads = action_runner.orjson.loads

        def tracked_to_json(data: Any) -> bytes:
            thread_ids["to_json"] = threading.get_ident()
            return real_to_json(data)

        def tracked_loads(raw: bytes) -> Any:
            thread_ids["loads"] = threading.get_ident()
            return real_orjson_loads(raw)

        monkeypatch.setattr(action_runner, "to_json", tracked_to_json)
        monkeypatch.setattr(action_runner.orjson, "loads", tracked_loads)

        with patch("asyncio.create_subprocess_exec") as mock_subprocess:
            mock_proc = AsyncMock()
            mock_proc.returncode = 0
            mock_proc.communicate = AsyncMock(
                return_value=(orjson.dumps({"success": True, "result": {"v": 9}}), b"")
            )
            mock_subprocess.return_value = mock_proc

            result = await runner._execute_direct(
                input=mock_run_action_input,
                role=mock_role,
                registry_paths=[base_dir],
                secret_projection=_empty_secret_projection(),
            )

        assert result == {"v": 9}
        assert thread_ids["to_json"] != loop_thread_id
        assert thread_ids["loads"] != loop_thread_id

    @pytest.mark.anyio
    async def test_sandbox_cleanup_falls_back_synchronously_when_pool_shut_down(
        self,
        temp_cache_dir: Path,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        delegated_cgroup: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """If the offload pool rejects scheduling during teardown, job_dir is still deleted."""
        del delegated_cgroup
        runner = ActionRunner(cache_dir=temp_cache_dir)
        seen_job_dirs: list[Path] = []
        real_run_blocking = action_runner.run_blocking_rejoin_on_cancel
        calls = 0

        async def fail_on_cleanup(op: Any, *, executor: Any = None) -> Any:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("cannot schedule new futures after shutdown")
            return await real_run_blocking(op, executor=executor)

        async def fake_execute_action(
            _self: action_runner.NsjailExecutor,
            job_dir: Path,
            _config: action_runner.ActionSandboxConfig,
        ) -> SandboxResult:
            seen_job_dirs.append(job_dir)
            return SandboxResult(success=True, output={"ok": True})

        monkeypatch.setattr(
            action_runner, "run_blocking_rejoin_on_cancel", fail_on_cleanup
        )
        monkeypatch.setattr(
            action_runner.NsjailExecutor, "execute_action", fake_execute_action
        )

        resolved_context = ResolvedContext(
            action_impl=ActionImplementation(
                type="udf",
                action_name="core.http_request",
                module="tracecat_registry.core.http",
                name="http_request",
            ),
            evaluated_args={"url": "https://example.com"},
            workspace_id=str(mock_role.workspace_id),
            workflow_id=str(mock_run_action_input.run_context.wf_id),
            run_id=str(mock_run_action_input.run_context.wf_run_id),
            executor_token="token",
        )

        result = await runner._execute_sandboxed(
            input=mock_run_action_input,
            role=mock_role,
            registry_paths=[],
            secret_projection=_empty_secret_projection(),
            resolved_context=resolved_context,
        )

        assert result == {"ok": True}
        assert len(seen_job_dirs) == 1
        assert not seen_job_dirs[0].exists()

    @pytest.mark.anyio
    async def test_execute_sandboxed_uses_baked_pyc_when_header_matches(
        self,
        tmp_path: Path,
        temp_cache_dir: Path,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        delegated_cgroup: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Valid checked-hash minimal_runner.pyc skips copying minimal_runner.py into job_dir."""
        del delegated_cgroup
        runner = ActionRunner(cache_dir=temp_cache_dir)
        rootfs = tmp_path / "rootfs"
        baked_pyc = rootfs / _BAKED_MINIMAL_RUNNER_REL_PATH
        baked_pyc.parent.mkdir(parents=True, exist_ok=True)
        minimal_runner_src = Path(action_runner.__file__).with_name("minimal_runner.py")
        py_compile.compile(
            str(minimal_runner_src),
            cfile=str(baked_pyc),
            dfile="/usr/local/lib/tracecat/minimal_runner.py",
            doraise=True,
            invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH,
        )
        has_valid_baked_minimal_runner.cache_clear()
        monkeypatch.setattr(config, "TRACECAT__SANDBOX_ROOTFS_PATH", str(rootfs))

        observed: list[tuple[bool, bool]] = []

        async def fake_execute_action(
            executor_self: action_runner.NsjailExecutor,
            job_dir: Path,
            sandbox_cfg: action_runner.ActionSandboxConfig,
        ) -> SandboxResult:
            assert executor_self.rootfs == rootfs
            observed.append(
                (sandbox_cfg.use_baked_runner, (job_dir / "minimal_runner.py").exists())
            )
            return SandboxResult(success=True, output={"ok": True})

        monkeypatch.setattr(
            action_runner.NsjailExecutor, "execute_action", fake_execute_action
        )
        resolved_context = ResolvedContext(
            action_impl=ActionImplementation(
                type="udf",
                action_name="core.http_request",
                module="tracecat_registry.core.http",
                name="http_request",
            ),
            evaluated_args={"url": "https://example.com"},
            workspace_id=str(mock_role.workspace_id),
            workflow_id=str(mock_run_action_input.run_context.wf_id),
            run_id=str(mock_run_action_input.run_context.wf_run_id),
            executor_token="token",
        )

        result = await runner._execute_sandboxed(
            input=mock_run_action_input,
            role=mock_role,
            registry_paths=[],
            secret_projection=_empty_secret_projection(),
            resolved_context=resolved_context,
        )

        assert result == {"ok": True}
        assert observed == [(True, False)]

    @pytest.mark.anyio
    async def test_execute_sandboxed_falls_back_to_py_on_baked_pyc_mismatch(
        self,
        tmp_path: Path,
        temp_cache_dir: Path,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        delegated_cgroup: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Header mismatch on baked minimal_runner.pyc falls back to copying minimal_runner.py."""
        del delegated_cgroup
        runner = ActionRunner(cache_dir=temp_cache_dir)
        rootfs = tmp_path / "rootfs"
        baked_pyc = rootfs / _BAKED_MINIMAL_RUNNER_REL_PATH
        baked_pyc.parent.mkdir(parents=True, exist_ok=True)
        minimal_runner_src = Path(action_runner.__file__).with_name("minimal_runner.py")
        py_compile.compile(
            str(minimal_runner_src),
            cfile=str(baked_pyc),
            doraise=True,
            invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH,
        )
        # Corrupt magic number to simulate host/rootfs Python minor-version skew.
        raw = baked_pyc.read_bytes()
        baked_pyc.write_bytes(b"\xff\xff\xff\xff" + raw[4:])
        has_valid_baked_minimal_runner.cache_clear()
        monkeypatch.setattr(config, "TRACECAT__SANDBOX_ROOTFS_PATH", str(rootfs))

        observed: list[tuple[bool, bool]] = []

        async def fake_execute_action(
            executor_self: action_runner.NsjailExecutor,
            job_dir: Path,
            sandbox_cfg: action_runner.ActionSandboxConfig,
        ) -> SandboxResult:
            assert executor_self.rootfs == rootfs
            observed.append(
                (sandbox_cfg.use_baked_runner, (job_dir / "minimal_runner.py").exists())
            )
            return SandboxResult(success=True, output={"ok": True})

        monkeypatch.setattr(
            action_runner.NsjailExecutor, "execute_action", fake_execute_action
        )
        resolved_context = ResolvedContext(
            action_impl=ActionImplementation(
                type="udf",
                action_name="core.http_request",
                module="tracecat_registry.core.http",
                name="http_request",
            ),
            evaluated_args={"url": "https://example.com"},
            workspace_id=str(mock_role.workspace_id),
            workflow_id=str(mock_run_action_input.run_context.wf_id),
            run_id=str(mock_run_action_input.run_context.wf_run_id),
            executor_token="token",
        )

        result = await runner._execute_sandboxed(
            input=mock_run_action_input,
            role=mock_role,
            registry_paths=[],
            secret_projection=_empty_secret_projection(),
            resolved_context=resolved_context,
        )

        assert result == {"ok": True}
        assert observed == [(False, True)]
