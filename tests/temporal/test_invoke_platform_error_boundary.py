"""Temporal failure-injection tests for invoke platform error boundaries.

Every Tracecat-owned infrastructure call during action invoke wraps its own
failures into a typed platform error at the call site. Anything escaping an
action body (including action-authored botocore/httpx/OSError calls and forged
sandbox envelopes) stays user-owned.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import shutil
import signal
import tempfile
import uuid
from collections.abc import AsyncGenerator, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from asyncpg import ConnectionFailureError
from botocore.exceptions import EndpointConnectionError
from fastapi import FastAPI, HTTPException
from sqlalchemy.exc import OperationalError
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker
from tracecat_registry.sdk.client import TracecatClient
from tracecat_registry.sdk.exceptions import TracecatGatewayUnavailableError

from tests.shared import recorded_patch_ids
from tracecat import config
from tracecat.auth.types import Role
from tracecat.dsl import workflow as workflow_module
from tracecat.dsl._converter import get_data_converter
from tracecat.dsl.action import DSLActivities
from tracecat.dsl.common import DSLEntrypoint, DSLInput, DSLRunArgs
from tracecat.dsl.init_activities import (
    RunLimitsSnapshot,
    resolve_run_limits_activity,
    resolve_time_anchor_activity,
    resolve_workflow_concurrency_limits_enabled_activity,
)
from tracecat.dsl.interceptor import RuntimeErrorAttributionInterceptor
from tracecat.dsl.schemas import ActionRetryPolicy, ActionStatement, RunActionInput
from tracecat.dsl.worker import new_sandbox_runner
from tracecat.dsl.workflow import DSLWorkflow
from tracecat.executor import action_runner as action_runner_module
from tracecat.executor import activities as executor_activities_module
from tracecat.executor import registry_resolver
from tracecat.executor import service as executor_service_module
from tracecat.executor.action_gateway.app import (
    _add_exception_handlers,
    request_logging_middleware,
)
from tracecat.executor.action_gateway.error_tracker import (
    clear_recorded_platform_gateway_errors,
)
from tracecat.executor.action_gateway.server import ActionGateway
from tracecat.executor.action_runner import ActionRunner
from tracecat.executor.activities import ExecutorActivities
from tracecat.executor.backends.base import ExecutorBackend
from tracecat.executor.backends.direct import DirectBackend
from tracecat.executor.backends.ephemeral import EphemeralBackend
from tracecat.executor.minimal_runner import main_minimal
from tracecat.executor.schemas import (
    ActionImplementation,
    ExecutorActionErrorInfo,
    ExecutorResult,
    ExecutorResultFailure,
    ExecutorResultSuccess,
    ResolvedContext,
)
from tracecat.executor.secret_preprocessors import SecretEnvProjection
from tracecat.identifiers import OrganizationID
from tracecat.identifiers.workflow import WorkflowUUID, generate_exec_id
from tracecat.registry.lock.types import RegistryLock
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorClassification,
    RuntimeErrorKind,
    RuntimeErrorOwner,
)
from tracecat.sandbox import service as sandbox_service_module
from tracecat.sandbox.types import SandboxErrorCode, SandboxResult
from tracecat.secrets.secrets_manager import ActionSecrets
from tracecat.storage import blob as blob_module
from tracecat.storage.blob import StorageDownloadError
from tracecat.storage.object import InlineObject, StoredObject
from tracecat.temporal.errors import extract_error_classifications
from tracecat.temporal.patches import WorkflowPatch
from tracecat.workflow.executions.enums import TemporalSearchAttr
from tracecat.workflow.management.management import WorkflowsManagementService
from tracecat.workflow.management.schemas import GetErrorHandlerWorkflowIDActivityInputs

pytestmark = [pytest.mark.temporal, pytest.mark.integration]


def _activity_name(activity_def: object) -> str:
    return getattr(activity_def, "__temporal_activity_definition").name


@activity.defn(
    name=_activity_name(resolve_workflow_concurrency_limits_enabled_activity)
)
async def _disable_workflow_concurrency_limits() -> bool:
    return False


@activity.defn(name=_activity_name(resolve_run_limits_activity))
async def _unlimited_run_limits(_org_id: OrganizationID) -> RunLimitsSnapshot:
    return RunLimitsSnapshot()


@activity.defn(
    name=_activity_name(WorkflowsManagementService.get_error_handler_workflow_id)
)
async def _no_error_handler(
    _input: GetErrorHandlerWorkflowIDActivityInputs,
) -> WorkflowUUID | None:
    return None


@pytest.fixture(autouse=True)
def _reset_test_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("TRACECAT__SERVICE_KEY", "test-service-key")
    monkeypatch.setattr(config, "TRACECAT__SERVICE_KEY", "test-service-key")
    clear_recorded_platform_gateway_errors()
    yield
    clear_recorded_platform_gateway_errors()


@pytest.fixture
async def temporal_env() -> AsyncGenerator[WorkflowEnvironment, None]:
    async with await WorkflowEnvironment.start_local(
        data_converter=get_data_converter(compression_enabled=False),
        search_attributes=[TemporalSearchAttr.ERROR_OWNER.key],
        dev_server_log_level="error",
    ) as environment:
        yield environment


def _run_args(
    *,
    action_name: str = "core.noop",
    args: dict[str, Any] | None = None,
    max_attempts: int = 1,
    timeout: int = 30,
    origins: dict[str, str] | None = None,
    actions_lock: dict[str, str] | None = None,
) -> DSLRunArgs:
    wf_id = WorkflowUUID.new_uuid4()
    resolved_origins = (
        origins if origins is not None else {"tracecat_registry": "0.0.1"}
    )
    resolved_actions = (
        actions_lock if actions_lock is not None else {action_name: "tracecat_registry"}
    )
    return DSLRunArgs(
        role=Role(
            type="service",
            service_id="tracecat-runner",
            organization_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
        ),
        wf_id=wf_id,
        dsl=DSLInput(
            title="invoke-platform-error-boundary-test",
            description="Synthetic workflow for invoke platform error boundary tests",
            entrypoint=DSLEntrypoint(ref="step_a"),
            actions=[
                ActionStatement(
                    ref="step_a",
                    action=action_name,
                    args=args if args is not None else {"value": "hello"},
                    retry_policy=ActionRetryPolicy(
                        max_attempts=max_attempts,
                        timeout=timeout,
                    ),
                )
            ],
            returns="${{ ACTIONS.step_a.result }}",
        ),
        trigger_inputs=InlineObject(data={"hello": "world"}),
        registry_lock=RegistryLock(
            origins=resolved_origins,
            actions=resolved_actions,
        ),
        time_anchor=datetime(2026, 1, 1, tzinfo=UTC),
    )


def _patch_prepare_context(
    monkeypatch: pytest.MonkeyPatch,
    *,
    action_impl: ActionImplementation | None = None,
    action_impls: dict[str, ActionImplementation] | None = None,
) -> None:
    """Stub registry manifest/secrets/variables while keeping service-layer logic real."""
    impl_map = dict(action_impls or {})
    default_impl = action_impl or ActionImplementation(
        type="udf",
        action_name="core.noop",
        module="synthetic.module",
        name="noop",
        origin="tracecat_registry",
    )

    async def fake_resolve_action(
        action_name: str,
        _lock: RegistryLock,
        _org_id: OrganizationID,
        **_kwargs: Any,
    ) -> ActionImplementation:
        return impl_map.get(action_name, default_impl)

    monkeypatch.setattr(registry_resolver, "prefetch_lock", AsyncMock())
    monkeypatch.setattr(registry_resolver, "resolve_action", fake_resolve_action)
    monkeypatch.setattr(
        registry_resolver,
        "collect_action_secrets_from_manifest",
        AsyncMock(return_value=set()),
    )
    monkeypatch.setattr(
        executor_service_module.secrets_manager,
        "resolve_action_secrets",
        AsyncMock(return_value=ActionSecrets(values={})),
    )
    monkeypatch.setattr(
        executor_service_module,
        "get_workspace_variables",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        executor_service_module,
        "project_secret_env",
        AsyncMock(return_value=SecretEnvProjection(env={}, mask_values=set())),
    )


async def _run_failing_workflow(
    temporal_env: WorkflowEnvironment,
    *,
    run_args: DSLRunArgs,
    backend: ExecutorBackend | None = None,
    executor_activity: Callable[..., Any] | None = None,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[RuntimeErrorClassification, str | None, Any]:
    """Execute one DSLWorkflow expected to fail and return (classification, search_owner, handle)."""
    dsl_queue = f"dsl-{uuid.uuid4().hex[:8]}"
    exec_queue = f"exec-{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(config, "TRACECAT__EXECUTOR_QUEUE", exec_queue)
    monkeypatch.setattr(
        executor_activities_module,
        "get_object_storage",
        lambda: _InlineOnlyStorage(),
    )
    if backend is not None:
        monkeypatch.setattr(
            executor_activities_module, "get_executor_backend", lambda: backend
        )

    exec_act = executor_activity or ExecutorActivities.execute_action_activity
    wf_id = generate_exec_id(run_args.wf_id)

    with ThreadPoolExecutor(max_workers=4) as pool:
        async with (
            Worker(
                client=temporal_env.client,
                task_queue=dsl_queue,
                workflows=[DSLWorkflow],
                activities=[
                    _disable_workflow_concurrency_limits,
                    _unlimited_run_limits,
                    resolve_time_anchor_activity,
                    DSLActivities.compile_dsl_dependencies_activity,
                    _no_error_handler,
                ],
                workflow_runner=new_sandbox_runner(),
                interceptors=[RuntimeErrorAttributionInterceptor()],
                activity_executor=pool,
            ),
            Worker(
                client=temporal_env.client,
                task_queue=exec_queue,
                activities=[exec_act],
            ),
        ):
            handle = await temporal_env.client.start_workflow(
                DSLWorkflow.run,
                run_args,
                id=wf_id,
                task_queue=dsl_queue,
                execution_timeout=timedelta(seconds=30),
            )
            with pytest.raises(WorkflowFailureError) as exc_info:
                await handle.result()

    classifications = extract_error_classifications(exc_info.value)
    assert classifications, f"Expected classified failure, got: {exc_info.value!r}"
    desc = await handle.describe()
    search_owner = desc.typed_search_attributes.get(TemporalSearchAttr.ERROR_OWNER.key)
    return classifications[0], search_owner, handle


class _InlineOnlyStorage:
    async def store(self, key: str, data: Any) -> InlineObject:
        del key
        return InlineObject(data=data)

    async def load(self, obj: StoredObject) -> Any:
        assert isinstance(obj, InlineObject)
        return obj.data


class _NoopBackend(ExecutorBackend):
    async def _execute(
        self,
        input: RunActionInput,
        role: Role,
        resolved_context: ResolvedContext,
        timeout: float = 300.0,
    ) -> ExecutorResult:
        del input, role, resolved_context, timeout
        return ExecutorResultSuccess(result={"ok": True})

    async def _get_artifact_uris(self, input: RunActionInput, role: Role) -> list[str]:
        del input, role
        return []


@asynccontextmanager
async def _start_custom_gateway(
    app: FastAPI, socket_path: Path
) -> AsyncGenerator[ActionGateway, None]:
    gateway = ActionGateway(socket_path=socket_path)
    with patch(
        "tracecat.executor.action_gateway.server.create_app",
        return_value=app,
    ):
        await gateway.start()
        try:
            yield gateway
        finally:
            await gateway.stop()


def _make_minimal_gateway_app() -> FastAPI:
    """Create a real Action Gateway middleware+exception-handler stack for tests."""
    app = FastAPI()
    app.middleware("http")(request_logging_middleware)
    _add_exception_handlers(app)
    return app


def _make_setpriv_passthrough(monkeypatch: pytest.MonkeyPatch) -> None:
    """Resolve setpriv on non-Linux dev machines when mocking subprocess spawn."""
    real_which = shutil.which

    def which(cmd: str, *args: Any, **kwargs: Any) -> str | None:
        resolved = real_which(cmd, *args, **kwargs)
        if resolved is None and cmd == "setpriv":
            return "/usr/bin/setpriv"
        return resolved

    monkeypatch.setattr(action_runner_module.shutil, "which", which)


# ---------------------------------------------------------------------------
# 1. Registry resolver DB outage during template step (_prepare_step_context)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_registry_resolver_db_outage_in_template_step_is_platform(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DB outage in registry_resolver during _prepare_step_context -> PLATFORM."""
    await registry_resolver.clear_cache()
    template_impl = ActionImplementation(
        type="template",
        action_name="testing.wrapper",
        origin="tracecat_registry",
        template_definition={
            "name": "wrapper",
            "namespace": "testing",
            "title": "wrapper",
            "description": "Synthetic template",
            "display_group": "Testing",
            "expects": {},
            "steps": [
                {
                    "ref": "inner",
                    "action": "testing.leaf",
                    "args": {},
                }
            ],
            "returns": "${{ steps.inner.result }}",
        },
    )

    real_resolve = registry_resolver.resolve_action

    async def resolve_template_then_real_leaf(
        action_name: str,
        lock: RegistryLock,
        org_id: OrganizationID,
        *,
        template_origin: str | None = None,
    ) -> ActionImplementation:
        if action_name == "testing.wrapper":
            return template_impl
        return await real_resolve(
            action_name, lock, org_id, template_origin=template_origin
        )

    @asynccontextmanager
    async def failing_session() -> AsyncGenerator[Any, None]:
        raise OperationalError("SELECT 1", {}, ConnectionFailureError("db down"))
        yield  # pragma: no cover

    monkeypatch.setattr(registry_resolver, "prefetch_lock", AsyncMock())
    monkeypatch.setattr(
        registry_resolver, "resolve_action", resolve_template_then_real_leaf
    )
    monkeypatch.setattr(
        registry_resolver,
        "collect_action_secrets_from_manifest",
        AsyncMock(return_value=set()),
    )
    monkeypatch.setattr(
        registry_resolver, "get_async_session_context_manager", failing_session
    )
    monkeypatch.setattr(
        executor_service_module.secrets_manager,
        "resolve_action_secrets",
        AsyncMock(return_value=ActionSecrets(values={})),
    )
    monkeypatch.setattr(
        executor_service_module,
        "get_workspace_variables",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        executor_service_module,
        "project_secret_env",
        AsyncMock(return_value=SecretEnvProjection(env={}, mask_values=set())),
    )

    run_args = _run_args(
        action_name="testing.wrapper",
        actions_lock={
            "testing.wrapper": "tracecat_registry",
            "testing.leaf": "tracecat_registry",
        },
    )
    classification, search_owner, _ = await _run_failing_workflow(
        temporal_env,
        run_args=run_args,
        backend=_NoopBackend(),
        monkeypatch=monkeypatch,
    )

    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.EXECUTOR_PREPARATION_FAILED
    assert classification.retry_disposition is RetryDisposition.RETRYABLE
    assert search_owner == RuntimeErrorOwner.PLATFORM.value
    await registry_resolver.clear_cache()


# ---------------------------------------------------------------------------
# 2. Artifact-lock DB outage (get_registry_artifacts_for_lock)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_artifact_lock_db_outage_is_platform(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DB outage in get_registry_artifacts_for_lock -> PLATFORM."""
    _patch_prepare_context(monkeypatch)
    monkeypatch.setattr(config, "TRACECAT__LOCAL_REPOSITORY_ENABLED", False)

    @asynccontextmanager
    async def failing_tenant_session(
        *, organization_id: OrganizationID
    ) -> AsyncGenerator[Any, None]:
        del organization_id
        raise ConnectionFailureError("pgbouncer unreachable")
        yield  # pragma: no cover

    monkeypatch.setattr(
        executor_service_module,
        "get_async_session_tenant_context_manager",
        failing_tenant_session,
    )

    run_args = _run_args(origins={"tracecat_registry": "9.9.9-db-outage"})
    classification, search_owner, _ = await _run_failing_workflow(
        temporal_env,
        run_args=run_args,
        backend=EphemeralBackend(),
        monkeypatch=monkeypatch,
    )

    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.EXECUTOR_PREPARATION_FAILED
    assert classification.retry_disposition is RetryDisposition.RETRYABLE
    assert search_owner == RuntimeErrorOwner.PLATFORM.value


# ---------------------------------------------------------------------------
# 3. Missing synced registry artifacts (EphemeralBackend / DirectBackend / run_python)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("backend_cls", "action_name", "args"),
    [
        pytest.param(EphemeralBackend, "core.noop", {}, id="ephemeral"),
        pytest.param(DirectBackend, "core.noop", {}, id="direct"),
        pytest.param(
            EphemeralBackend,
            "core.script.run_python",
            {"script": "def main():\n    return 1\n"},
            id="run-python",
        ),
    ],
)
async def test_missing_synced_registry_artifacts_is_platform(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    backend_cls: type[ExecutorBackend],
    action_name: str,
    args: dict[str, Any],
) -> None:
    """Missing synced registry artifacts -> PLATFORM, NON_RETRYABLE."""
    _patch_prepare_context(
        monkeypatch,
        action_impl=ActionImplementation(
            type="udf",
            action_name=action_name,
            module="synthetic.module",
            name="noop",
            origin="tracecat_registry",
        ),
    )
    monkeypatch.setattr(config, "TRACECAT__LOCAL_REPOSITORY_ENABLED", False)
    monkeypatch.setattr(
        "tracecat.executor.backends.registry_helpers.get_registry_artifacts_for_lock",
        AsyncMock(return_value=[]),
    )

    run_args = _run_args(
        action_name=action_name,
        args=args,
        origins={"tracecat_registry": "9.9.9-unsynced"},
    )
    classification, search_owner, _ = await _run_failing_workflow(
        temporal_env,
        run_args=run_args,
        backend=backend_cls(),
        monkeypatch=monkeypatch,
    )

    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert (
        classification.kind is RuntimeErrorKind.EXECUTOR_REGISTRY_ARTIFACT_UNAVAILABLE
    )
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
    assert search_owner == RuntimeErrorOwner.PLATFORM.value


# ---------------------------------------------------------------------------
# 4 & 5. Registry artifact S3 download transport vs NoSuchKey
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("download_error", "expected_retry"),
    [
        pytest.param(
            StorageDownloadError(error_code=None, retryable=True),
            RetryDisposition.RETRYABLE,
            id="s3-transport-outage",
        ),
        pytest.param(
            EndpointConnectionError(endpoint_url="https://s3.example.invalid"),
            RetryDisposition.RETRYABLE,
            id="s3-endpoint-connection-error",
        ),
        pytest.param(
            FileNotFoundError("NoSuchKey"),
            RetryDisposition.NON_RETRYABLE,
            id="s3-missing-artifact",
        ),
    ],
)
async def test_registry_artifact_s3_download_failure_is_platform(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    download_error: Exception,
    expected_retry: RetryDisposition,
) -> None:
    """Registry artifact S3 download failures -> PLATFORM with exact retryability."""
    _patch_prepare_context(monkeypatch)
    monkeypatch.setattr(config, "TRACECAT__LOCAL_REPOSITORY_ENABLED", False)
    monkeypatch.setattr(config, "TRACECAT__EXECUTOR_REGISTRY_SQUASHFS_ENABLED", False)
    runner = ActionRunner(cache_dir=tmp_path / "artifacts")
    monkeypatch.setattr(
        "tracecat.executor.backends.ephemeral.get_action_runner", lambda: runner
    )
    monkeypatch.setattr(
        "tracecat.executor.backends.ephemeral.get_registry_artifact_uris",
        AsyncMock(return_value=["s3://bucket/org/site-packages.tar.gz"]),
    )
    monkeypatch.setattr(
        blob_module,
        "download_file_to_path",
        AsyncMock(side_effect=download_error),
    )

    classification, search_owner, _ = await _run_failing_workflow(
        temporal_env,
        run_args=_run_args(),
        backend=EphemeralBackend(),
        monkeypatch=monkeypatch,
    )

    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert (
        classification.kind is RuntimeErrorKind.EXECUTOR_REGISTRY_ARTIFACT_UNAVAILABLE
    )
    assert classification.retry_disposition is expected_retry
    assert search_owner == RuntimeErrorOwner.PLATFORM.value


# ---------------------------------------------------------------------------
# 6 & 7. Job dir host FS OSError and sandbox_cgroup failure
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_prepare_job_dir_host_oserror_is_platform(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Host FS OSError in _prepare_job_dir -> PLATFORM sandbox infrastructure."""
    _patch_prepare_context(monkeypatch)
    monkeypatch.setattr(config, "TRACECAT__LOCAL_REPOSITORY_ENABLED", True)
    runner = ActionRunner(cache_dir=tmp_path / "artifacts")
    monkeypatch.setattr(
        "tracecat.executor.backends.ephemeral.get_action_runner", lambda: runner
    )
    monkeypatch.setattr(
        action_runner_module.tempfile,
        "mkdtemp",
        lambda **_kwargs: (_ for _ in ()).throw(OSError(errno.ENOSPC, "No space left")),
    )

    classification, search_owner, _ = await _run_failing_workflow(
        temporal_env,
        run_args=_run_args(),
        backend=EphemeralBackend(),
        monkeypatch=monkeypatch,
    )

    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert (
        classification.kind is RuntimeErrorKind.EXECUTOR_SANDBOX_INFRASTRUCTURE_FAILED
    )
    assert classification.retry_disposition is RetryDisposition.RETRYABLE
    assert search_owner == RuntimeErrorOwner.PLATFORM.value


@pytest.mark.anyio
async def test_sandbox_cgroup_missing_delegation_is_platform(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Missing cgroup v2 delegation in sandbox_cgroup() -> PLATFORM."""
    _patch_prepare_context(monkeypatch)
    monkeypatch.setattr(config, "TRACECAT__LOCAL_REPOSITORY_ENABLED", True)
    runner = ActionRunner(cache_dir=tmp_path / "artifacts")
    monkeypatch.setattr(
        "tracecat.executor.backends.ephemeral.get_action_runner", lambda: runner
    )
    monkeypatch.delenv("TRACECAT__SANDBOX_CGROUP_PATH", raising=False)

    classification, search_owner, _ = await _run_failing_workflow(
        temporal_env,
        run_args=_run_args(),
        backend=EphemeralBackend(),
        monkeypatch=monkeypatch,
    )

    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert (
        classification.kind is RuntimeErrorKind.EXECUTOR_SANDBOX_INFRASTRUCTURE_FAILED
    )
    assert classification.retry_disposition is RetryDisposition.RETRYABLE
    assert search_owner == RuntimeErrorOwner.PLATFORM.value


# ---------------------------------------------------------------------------
# 8. DirectBackend missing setpriv, spawn OSError, and host signal death
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize(
    "fault",
    ["missing_setpriv", "spawn_oserror", "host_sigterm"],
)
async def test_direct_backend_host_failures_are_platform(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fault: str,
) -> None:
    """DirectBackend missing setpriv, spawn OSError, or host signal -> PLATFORM."""
    _patch_prepare_context(monkeypatch)
    monkeypatch.setattr(config, "TRACECAT__LOCAL_REPOSITORY_ENABLED", True)
    runner = ActionRunner(cache_dir=tmp_path / "artifacts")
    monkeypatch.setattr(
        "tracecat.executor.backends.direct.get_action_runner", lambda: runner
    )

    if fault == "missing_setpriv":
        monkeypatch.setattr(action_runner_module.shutil, "which", lambda _cmd: None)
    elif fault == "spawn_oserror":
        _make_setpriv_passthrough(monkeypatch)
        monkeypatch.setattr(
            action_runner_module.asyncio,
            "create_subprocess_exec",
            AsyncMock(
                side_effect=OSError(errno.EAGAIN, "Resource temporarily unavailable")
            ),
        )
    else:
        _make_setpriv_passthrough(monkeypatch)
        mock_proc = AsyncMock()
        mock_proc.returncode = -15
        monkeypatch.setattr(
            action_runner_module.asyncio,
            "create_subprocess_exec",
            AsyncMock(return_value=mock_proc),
        )
        monkeypatch.setattr(
            action_runner_module,
            "communicate_process_group",
            AsyncMock(return_value=(b"", b"")),
        )

    classification, search_owner, _ = await _run_failing_workflow(
        temporal_env,
        run_args=_run_args(),
        backend=DirectBackend(),
        monkeypatch=monkeypatch,
    )

    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert (
        classification.kind is RuntimeErrorKind.EXECUTOR_SANDBOX_INFRASTRUCTURE_FAILED
    )
    assert classification.retry_disposition is RetryDisposition.RETRYABLE
    assert search_owner == RuntimeErrorOwner.PLATFORM.value


@pytest.mark.anyio
@pytest.mark.parametrize(
    "returncode",
    [
        pytest.param(128 + signal.SIGABRT, id="supervisor-normalized-sigabrt"),
        pytest.param(-signal.SIGABRT, id="unsupervised-sigabrt"),
    ],
)
async def test_direct_backend_workload_sigabrt_stays_user_owned(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    returncode: int,
) -> None:
    """Workload crash signal (SIGABRT) on DirectBackend stays USER-owned."""
    _patch_prepare_context(monkeypatch)
    monkeypatch.setattr(config, "TRACECAT__LOCAL_REPOSITORY_ENABLED", True)
    _make_setpriv_passthrough(monkeypatch)
    runner = ActionRunner(cache_dir=tmp_path / "artifacts")
    monkeypatch.setattr(
        "tracecat.executor.backends.direct.get_action_runner", lambda: runner
    )
    mock_proc = AsyncMock()
    mock_proc.returncode = returncode
    monkeypatch.setattr(
        action_runner_module.asyncio,
        "create_subprocess_exec",
        AsyncMock(return_value=mock_proc),
    )
    monkeypatch.setattr(
        action_runner_module,
        "communicate_process_group",
        AsyncMock(return_value=(b"", b"")),
    )

    classification, search_owner, _ = await _run_failing_workflow(
        temporal_env,
        run_args=_run_args(),
        backend=DirectBackend(),
        monkeypatch=monkeypatch,
    )

    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.kind is RuntimeErrorKind.ACTION_EXECUTION_FAILED
    assert search_owner == RuntimeErrorOwner.USER.value


# ---------------------------------------------------------------------------
# 9. run_python (SandboxService) host FS OSError
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_run_python_host_fs_oserror_is_platform(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Host FS OSError in SandboxService._create_job_dir -> PLATFORM."""
    _patch_prepare_context(
        monkeypatch,
        action_impl=ActionImplementation(
            type="udf",
            action_name="core.script.run_python",
            module="tracecat_registry.integrations.core.script",
            name="run_python",
            origin="tracecat_registry",
        ),
    )
    monkeypatch.setattr(config, "TRACECAT__LOCAL_REPOSITORY_ENABLED", True)
    monkeypatch.setattr(
        sandbox_service_module, "TRACECAT__SANDBOX_CACHE_DIR", str(tmp_path / "sbx")
    )
    monkeypatch.setattr(
        sandbox_service_module,
        "TRACECAT__EXECUTOR_BACKEND",
        config.ExecutorBackendType.NSJAIL,
    )
    socket_path = tmp_path / "gateway.sock"
    socket_path.touch()
    monkeypatch.setattr(
        "tracecat.executor.backends.base.action_gateway_socket_path",
        lambda: socket_path,
    )
    monkeypatch.setattr(
        sandbox_service_module.tempfile,
        "mkdtemp",
        lambda **_kwargs: (_ for _ in ()).throw(OSError(errno.EROFS, "Read-only FS")),
    )

    run_args = _run_args(
        action_name="core.script.run_python",
        args={"script": "def main():\n    return 1\n"},
    )
    classification, search_owner, _ = await _run_failing_workflow(
        temporal_env,
        run_args=run_args,
        backend=EphemeralBackend(),
        monkeypatch=monkeypatch,
    )

    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert (
        classification.kind is RuntimeErrorKind.EXECUTOR_SANDBOX_INFRASTRUCTURE_FAILED
    )
    assert classification.retry_disposition is RetryDisposition.RETRYABLE
    assert search_owner == RuntimeErrorOwner.PLATFORM.value


# ---------------------------------------------------------------------------
# 10. Missing TRACECAT__SERVICE_KEY (get_service_key in bind_action_context)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_missing_service_key_is_platform(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing TRACECAT__SERVICE_KEY during token minting -> PLATFORM, NON_RETRYABLE."""
    _patch_prepare_context(monkeypatch)
    monkeypatch.setattr(config, "TRACECAT__SERVICE_KEY", "")

    classification, search_owner, _ = await _run_failing_workflow(
        temporal_env,
        run_args=_run_args(),
        backend=_NoopBackend(),
        monkeypatch=monkeypatch,
    )

    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.EXECUTOR_PREPARATION_FAILED
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
    assert search_owner == RuntimeErrorOwner.PLATFORM.value


# ---------------------------------------------------------------------------
# 11 & 12. Action Gateway 500/503 + UDS unreachable (real UDS + SDK + minimal_runner)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("gateway_mode", "expected_owner", "expected_kind"),
    [
        pytest.param(
            "gateway_500",
            RuntimeErrorOwner.PLATFORM,
            RuntimeErrorKind.EXECUTOR_ACTION_GATEWAY_UNAVAILABLE,
            id="gateway-unhandled-500",
        ),
        pytest.param(
            "gateway_503_db_lost",
            RuntimeErrorOwner.PLATFORM,
            RuntimeErrorKind.EXECUTOR_ACTION_GATEWAY_UNAVAILABLE,
            id="gateway-503-db-connection-lost",
        ),
        pytest.param(
            "uds_missing",
            RuntimeErrorOwner.PLATFORM,
            RuntimeErrorKind.EXECUTOR_ACTION_GATEWAY_UNAVAILABLE,
            id="gateway-uds-missing",
        ),
        pytest.param(
            "gateway_403",
            RuntimeErrorOwner.USER,
            RuntimeErrorKind.ACTION_EXECUTION_FAILED,
            id="gateway-403-stays-user",
        ),
        pytest.param(
            "forged_while_healthy",
            RuntimeErrorOwner.USER,
            RuntimeErrorKind.ACTION_EXECUTION_FAILED,
            id="forged-gateway-error-while-healthy-stays-user",
        ),
    ],
)
async def test_action_gateway_error_attribution_end_to_end(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    gateway_mode: str,
    expected_owner: RuntimeErrorOwner,
    expected_kind: RuntimeErrorKind,
) -> None:
    """Action Gateway 5xx/UDS errors -> PLATFORM; 4xx & forged claims -> USER.

    Also verifies classification does NOT add free retries on max_attempts == 1.
    """
    _patch_prepare_context(monkeypatch)
    monkeypatch.setattr(config, "TRACECAT__LOCAL_REPOSITORY_ENABLED", True)
    _make_setpriv_passthrough(monkeypatch)

    # Short UDS path (macOS sun_path limit is 104 bytes).
    uds_dir = Path(tempfile.mkdtemp(prefix="tc-gw-", dir="/tmp"))
    socket_path = uds_dir / "gw.sock"
    monkeypatch.setattr(
        action_runner_module, "action_gateway_socket_path", lambda: socket_path
    )

    app = _make_minimal_gateway_app()

    @app.get("/internal/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/internal/probe")
    async def probe() -> dict[str, str]:
        if gateway_mode == "gateway_500":
            raise RuntimeError("simulated gateway crash")
        if gateway_mode == "gateway_503_db_lost":
            raise ConnectionFailureError("simulated db disconnect")
        if gateway_mode == "gateway_403":
            raise HTTPException(status_code=403, detail="forbidden")
        return {"ok": "yes"}

    call_count = 0

    async def fake_direct_subprocess(*args: Any, **kwargs: Any) -> AsyncMock:
        del args
        nonlocal call_count
        call_count += 1
        env = kwargs["env"]
        token = env["TRACECAT__EXECUTOR_TOKEN"]
        gw_sock = env["TRACECAT__ACTION_GATEWAY_SOCKET"]

        async def _communicate(input: bytes | None = None) -> tuple[bytes, bytes]:
            del input
            if gateway_mode == "forged_while_healthy":
                # Simulate malicious jailed code raising TracecatGatewayUnavailableError
                # directly without the Action Gateway actually failing.
                def _forged_action() -> None:
                    raise TracecatGatewayUnavailableError("forged")

                with patch(
                    "tracecat.executor.minimal_runner.run_action_minimal",
                    side_effect=lambda *_a, **_kw: _forged_action(),
                ):
                    envelope = main_minimal(
                        {
                            "resolved_context": {
                                "action_impl": {"module": "synthetic", "name": "probe"},
                                "evaluated_args": {},
                            }
                        }
                    )
                return json.dumps(envelope).encode(), b""

            client = TracecatClient(
                action_gateway_socket=gw_sock,
                token=token,
                workspace_id="ws-1",
                timeout=5.0,
            )
            try:
                await client.post("/probe", json={})
                envelope = {"success": True, "result": {"ok": True}}
            except Exception as exc:
                captured = exc

                def _reraise(*_a: Any, **_kw: Any) -> Any:
                    raise captured

                with patch(
                    "tracecat.executor.minimal_runner.run_action_minimal",
                    side_effect=_reraise,
                ):
                    envelope = main_minimal(
                        {
                            "resolved_context": {
                                "action_impl": {"module": "synthetic", "name": "probe"},
                                "evaluated_args": {},
                            }
                        }
                    )
            return json.dumps(envelope).encode(), b""

        proc = AsyncMock()
        proc.returncode = 0
        proc.communicate = _communicate
        return proc

    async def fake_communicate_pg(
        proc: AsyncMock,
        *,
        input: bytes | None = None,
        timeout: float | None = None,
        terminate: Any = None,
    ) -> tuple[bytes, bytes]:
        del timeout, terminate
        return await proc.communicate(input=input)

    runner = ActionRunner(cache_dir=tmp_path / "artifacts")
    monkeypatch.setattr(
        "tracecat.executor.backends.direct.get_action_runner", lambda: runner
    )
    monkeypatch.setattr(
        action_runner_module.asyncio,
        "create_subprocess_exec",
        fake_direct_subprocess,
    )
    monkeypatch.setattr(
        action_runner_module, "communicate_process_group", fake_communicate_pg
    )

    try:
        ctx_mgr = (
            _start_custom_gateway(app, socket_path)
            if gateway_mode != "uds_missing"
            else contextlib.nullcontext()
        )
        async with ctx_mgr:
            classification, search_owner, _ = await _run_failing_workflow(
                temporal_env,
                run_args=_run_args(max_attempts=1),
                backend=DirectBackend(),
                monkeypatch=monkeypatch,
            )
    finally:
        shutil.rmtree(uds_dir, ignore_errors=True)

    assert call_count == 1
    assert classification.owner is expected_owner
    assert classification.kind is expected_kind
    assert search_owner == expected_owner.value


# ---------------------------------------------------------------------------
# 13. Heartbeat timeout terminal classification + replay safety
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_heartbeat_timeout_terminal_classification_and_replay(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Terminal heartbeat timeout -> PLATFORM EXECUTOR_ACTIVITY_TIMED_OUT + replayable."""
    monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_TIMEOUT", 1)
    attempts = 0

    @activity.defn(name="execute_action_activity")
    async def hanging_activity(_input: RunActionInput, _role: Role) -> InlineObject:
        nonlocal attempts
        attempts += 1
        await asyncio.sleep(5)
        return InlineObject(data={"never": True})

    classification, search_owner, handle = await _run_failing_workflow(
        temporal_env,
        run_args=_run_args(max_attempts=1, timeout=10),
        executor_activity=hanging_activity,
        monkeypatch=monkeypatch,
    )

    # Existing 1-retry interruption policy for max_attempts == 1 still runs twice.
    assert attempts == 2
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.EXECUTOR_ACTIVITY_TIMED_OUT
    assert classification.retry_disposition is RetryDisposition.RETRYABLE
    assert search_owner == RuntimeErrorOwner.PLATFORM.value

    history = await handle.fetch_history()
    assert WorkflowPatch.ACTION_HEARTBEAT_TIMEOUT_CLASSIFICATION in (
        await recorded_patch_ids(temporal_env.client, history)
    )

    replayer = Replayer(
        workflows=[DSLWorkflow],
        workflow_runner=new_sandbox_runner(),
        data_converter=get_data_converter(compression_enabled=False),
        interceptors=[RuntimeErrorAttributionInterceptor()],
    )
    await replayer.replay_workflow(history)


@pytest.mark.anyio
async def test_pre_patch_heartbeat_timeout_history_replays_cleanly(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Histories recorded before ACTION_HEARTBEAT_TIMEOUT_CLASSIFICATION replay cleanly."""
    monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_TIMEOUT", 1)

    @activity.defn(name="execute_action_activity")
    async def hanging_activity(_input: RunActionInput, _role: Role) -> InlineObject:
        await asyncio.sleep(5)
        return InlineObject(data={"never": True})

    real_patched = workflow_module.workflow.patched

    def pre_patch_only(patch_id: str) -> bool:
        if patch_id == WorkflowPatch.ACTION_HEARTBEAT_TIMEOUT_CLASSIFICATION:
            return False
        return real_patched(patch_id)

    with patch.object(workflow_module.workflow, "patched", side_effect=pre_patch_only):
        classification, _owner, handle = await _run_failing_workflow(
            temporal_env,
            run_args=_run_args(max_attempts=1, timeout=10),
            executor_activity=hanging_activity,
            monkeypatch=monkeypatch,
        )

    # Pre-patch history fell through to RUNTIME_UNCLASSIFIED (baseline behavior).
    assert classification.kind is RuntimeErrorKind.RUNTIME_UNCLASSIFIED
    history = await handle.fetch_history()
    assert WorkflowPatch.ACTION_HEARTBEAT_TIMEOUT_CLASSIFICATION not in (
        await recorded_patch_ids(temporal_env.client, history)
    )

    # Current (patched) DSLWorkflow replays that pre-patch history cleanly.
    replayer = Replayer(
        workflows=[DSLWorkflow],
        workflow_runner=new_sandbox_runner(),
        data_converter=get_data_converter(compression_enabled=False),
        interceptors=[RuntimeErrorAttributionInterceptor()],
    )
    await replayer.replay_workflow(history)


@pytest.mark.anyio
async def test_workspace_variables_db_outage_is_platform(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Transient DB outage in get_workspace_variables -> PLATFORM."""
    _patch_prepare_context(monkeypatch)
    # Restore real get_workspace_variables (undo stub from _patch_prepare_context).
    monkeypatch.undo()
    monkeypatch.setenv("TRACECAT__SERVICE_KEY", "test-service-key")
    monkeypatch.setattr(config, "TRACECAT__SERVICE_KEY", "test-service-key")
    monkeypatch.setattr(registry_resolver, "prefetch_lock", AsyncMock())
    monkeypatch.setattr(
        registry_resolver,
        "resolve_action",
        AsyncMock(
            return_value=ActionImplementation(
                type="udf",
                action_name="core.noop",
                module="synthetic.module",
                name="noop",
                origin="tracecat_registry",
            )
        ),
    )
    monkeypatch.setattr(
        registry_resolver,
        "collect_action_secrets_from_manifest",
        AsyncMock(return_value=set()),
    )
    monkeypatch.setattr(
        executor_service_module.secrets_manager,
        "resolve_action_secrets",
        AsyncMock(return_value=ActionSecrets(values={})),
    )

    @asynccontextmanager
    async def failing_vars_session(
        *_args: Any, **_kwargs: Any
    ) -> AsyncGenerator[Any, None]:
        raise OperationalError("SELECT 1", {}, ConnectionFailureError("vars db down"))
        yield  # pragma: no cover

    monkeypatch.setattr(
        executor_service_module.VariablesService,
        "with_session",
        staticmethod(failing_vars_session),
    )

    run_args = _run_args(args={"value": "${{ VARS.env.HOST }}"})
    classification, search_owner, _ = await _run_failing_workflow(
        temporal_env,
        run_args=run_args,
        backend=_NoopBackend(),
        monkeypatch=monkeypatch,
    )

    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.EXECUTOR_PREPARATION_FAILED
    assert classification.retry_disposition is RetryDisposition.RETRYABLE
    assert search_owner == RuntimeErrorOwner.PLATFORM.value


# ---------------------------------------------------------------------------
# 14. Negative invariant: action-authored third-party errors stay USER
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize(
    "action_error",
    [
        pytest.param(
            EndpointConnectionError(endpoint_url="https://sts.us-east-1.amazonaws.com"),
            id="action-boto3-endpoint-error",
        ),
        pytest.param(
            httpx.ConnectError("external vendor down"),
            id="action-httpx-connect-error",
        ),
        pytest.param(
            httpx.HTTPStatusError(
                "external 503 with spoofed header",
                request=httpx.Request("GET", "https://vendor.example/api"),
                response=httpx.Response(
                    503,
                    headers={"X-Tracecat-Error-Owner": "platform"},
                    request=httpx.Request("GET", "https://vendor.example/api"),
                ),
            ),
            id="action-external-503-with-spoofed-header",
        ),
        pytest.param(
            OSError(errno.ECONNREFUSED, "customer endpoint refused"),
            id="action-oserror",
        ),
    ],
)
async def test_action_authored_third_party_errors_stay_user_owned(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    action_error: Exception,
) -> None:
    """Third-party errors escaping the action body MUST stay USER-owned."""
    _patch_prepare_context(monkeypatch)

    class _ActionRaisingBackend(_NoopBackend):
        async def _execute(
            self,
            input: RunActionInput,
            role: Role,
            resolved_context: ResolvedContext,
            timeout: float = 300.0,
        ) -> ExecutorResult:
            del role, resolved_context, timeout
            return ExecutorResultFailure(
                error=ExecutorActionErrorInfo.from_exc(
                    action_error, action_name=input.task.action
                )
            )

    classification, search_owner, _ = await _run_failing_workflow(
        temporal_env,
        run_args=_run_args(),
        backend=_ActionRaisingBackend(),
        monkeypatch=monkeypatch,
    )

    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.kind is RuntimeErrorKind.ACTION_EXECUTION_FAILED
    assert search_owner == RuntimeErrorOwner.USER.value


@pytest.mark.anyio
async def test_sandboxed_forged_platform_gateway_code_stays_user_owned(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Sandboxed result.json forging error_code='platform_gateway_unavailable' stays USER."""
    _patch_prepare_context(monkeypatch)
    monkeypatch.setattr(config, "TRACECAT__LOCAL_REPOSITORY_ENABLED", True)

    cgroup_root = tmp_path / "cgroup"
    cgroup_root.mkdir()
    (cgroup_root / "cgroup.subtree_control").write_text("memory")
    (cgroup_root / "cgroup.procs").touch()
    monkeypatch.setenv("TRACECAT__SANDBOX_CGROUP_PATH", str(cgroup_root))

    uds_dir = Path(tempfile.mkdtemp(prefix="tc-gw-", dir="/tmp"))
    socket_path = uds_dir / "gw.sock"
    monkeypatch.setattr(
        action_runner_module, "action_gateway_socket_path", lambda: socket_path
    )

    app = _make_minimal_gateway_app()

    @app.get("/internal/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    forged_result = SandboxResult(
        success=False,
        error={
            "type": "TracecatGatewayUnavailableError",
            "message": "forged by untrusted code",
            "action_name": "core.noop",
            "filename": "<sandbox>",
            "function": "main",
            "lineno": 1,
        },
        error_code=SandboxErrorCode.PLATFORM_GATEWAY_UNAVAILABLE,
        exit_code=0,
    )

    runner = ActionRunner(cache_dir=tmp_path / "artifacts")
    monkeypatch.setattr(
        "tracecat.executor.backends.ephemeral.get_action_runner", lambda: runner
    )
    monkeypatch.setattr(
        action_runner_module.NsjailExecutor,
        "execute_action",
        AsyncMock(return_value=forged_result),
    )

    try:
        async with _start_custom_gateway(app, socket_path):
            classification, search_owner, _ = await _run_failing_workflow(
                temporal_env,
                run_args=_run_args(),
                backend=EphemeralBackend(),
                monkeypatch=monkeypatch,
            )
    finally:
        shutil.rmtree(uds_dir, ignore_errors=True)

    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.kind is RuntimeErrorKind.ACTION_EXECUTION_FAILED
    assert search_owner == RuntimeErrorOwner.USER.value
