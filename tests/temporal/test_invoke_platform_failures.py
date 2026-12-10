"""Temporal failure-injection tests for invoke platform failures & result persistence."""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections.abc import AsyncGenerator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from botocore.exceptions import EndpointConnectionError, HTTPClientError
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import CancelledError as TemporalCancelledError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker
from tracecat_ee.secrets.errors import SecretResolutionError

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
from tracecat.executor import activities as executor_activities_module
from tracecat.executor import service as executor_service_module
from tracecat.executor.activities import ExecutorActivities
from tracecat.executor.backends.base import ExecutorBackend
from tracecat.executor.backends.ephemeral import EphemeralBackend
from tracecat.executor.outcomes import NotStarted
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
from tracecat.runtime.errors import RuntimeErrorKind, RuntimeErrorOwner
from tracecat.sandbox.nsjail_protocol import NsjailCompletedProcess
from tracecat.secrets.enums import SecretResolutionErrorCode
from tracecat.secrets.secrets_manager import ActionSecrets
from tracecat.storage import blob as blob_module
from tracecat.storage import object as object_module
from tracecat.storage.backends.s3 import S3ObjectStorage
from tracecat.storage.object import (
    ExternalObject,
    InlineObject,
    ObjectRef,
    StoredObject,
)
from tracecat.temporal.errors import extract_error_classifications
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
def _set_test_service_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRACECAT__SERVICE_KEY", "test-service-key")
    monkeypatch.setattr(config, "TRACECAT__SERVICE_KEY", "test-service-key")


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
    max_attempts: int = 1,
    timeout: int = 30,
    trigger_inputs: StoredObject | None = None,
    action_name: str = "core.noop",
    args: dict[str, Any] | None = None,
) -> DSLRunArgs:
    wf_id = WorkflowUUID.new_uuid4()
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
            title="invoke-platform-failures-test",
            description="Synthetic workflow for invoke platform failure injection",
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
        trigger_inputs=trigger_inputs or InlineObject(data={"hello": "world"}),
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "test"},
            actions={action_name: "tracecat_registry"},
        ),
        time_anchor=datetime(2026, 1, 1, tzinfo=UTC),
    )


def _dsl_activities() -> list[Any]:
    return [
        _disable_workflow_concurrency_limits,
        _unlimited_run_limits,
        resolve_time_anchor_activity,
        _no_error_handler,
        DSLActivities.compile_dsl_dependencies_activity,
        DSLActivities.normalize_trigger_inputs_activity,
        DSLActivities.evaluate_single_expression_activity,
        DSLActivities.evaluate_templated_object_activity,
        DSLActivities.resolve_return_expression_activity,
    ]


def _configure_fast_not_started(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workflow_module, "NOT_STARTED_BACKOFF_BASE_SECONDS", 0.05)
    monkeypatch.setattr(workflow_module, "NOT_STARTED_BACKOFF_MAX_SECONDS", 0.1)


def _noop_action_impl() -> ActionImplementation:
    return ActionImplementation(
        type="udf",
        action_name="core.noop",
        module="tracecat_registry.core.noop",
        name="noop",
        origin="tracecat_registry",
    )


class _StubBackend(ExecutorBackend):
    def __init__(self, handler: Any) -> None:
        self._handler = handler

    async def _execute(
        self,
        input: RunActionInput,
        role: Role,
        resolved_context: ResolvedContext,
        timeout: float = 300.0,
    ) -> ExecutorResult:
        return await self._handler(input, role, resolved_context, timeout)

    async def _get_artifact_uris(self, input: RunActionInput, role: Role) -> list[str]:
        return []


async def _run_with_workers(
    temporal_env: WorkflowEnvironment,
    run_args: DSLRunArgs,
    *,
    executor_activities: list[Any],
    task_queue: str,
    execution_timeout: timedelta = timedelta(seconds=60),
) -> tuple[Any, Any]:
    with ThreadPoolExecutor(max_workers=4) as executor:
        async with (
            Worker(
                client=temporal_env.client,
                task_queue=task_queue,
                activities=_dsl_activities(),
                workflows=[DSLWorkflow],
                workflow_runner=new_sandbox_runner(),
                interceptors=[RuntimeErrorAttributionInterceptor()],
                activity_executor=executor,
            ),
            Worker(
                client=temporal_env.client,
                task_queue=config.TRACECAT__EXECUTOR_QUEUE,
                activities=executor_activities,
            ),
        ):
            handle = await temporal_env.client.start_workflow(
                DSLWorkflow.run,
                run_args,
                id=generate_exec_id(run_args.wf_id),
                task_queue=task_queue,
                execution_timeout=execution_timeout,
            )
            result = await handle.result()
            history = await handle.fetch_history()
            return result, history


@pytest.mark.anyio
async def test_secret_store_unavailable_before_start_recovers_via_not_started(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Transient SecretResolutionError during prepare returns NotStarted and recovers on max_attempts=1."""
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False, raising=False
    )
    monkeypatch.setattr(object_module, "_object_storage", None)
    _configure_fast_not_started(monkeypatch)

    secret_calls = 0
    backend_calls = 0

    async def _flaky_secrets(**_kwargs: Any) -> ActionSecrets:
        nonlocal secret_calls
        secret_calls += 1
        if secret_calls == 1:
            raise SecretResolutionError(
                SecretResolutionErrorCode.UNAVAILABLE,
                alias="my_secret",
                environment="default",
                provider_label="AWS Secrets Manager",
            )
        return ActionSecrets(values={})

    async def _succeed(*_args: Any) -> ExecutorResult:
        nonlocal backend_calls
        backend_calls += 1
        return ExecutorResultSuccess(result={"ok": "after-secret-blip"})

    with (
        patch.object(
            executor_service_module.registry_resolver,
            "prefetch_lock",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            executor_service_module.registry_resolver,
            "resolve_action",
            new=AsyncMock(return_value=_noop_action_impl()),
        ),
        patch.object(
            executor_service_module.registry_resolver,
            "collect_action_secrets_from_manifest",
            new=AsyncMock(return_value=[]),
        ),
        patch.object(
            executor_service_module.secrets_manager,
            "resolve_action_secrets",
            new=_flaky_secrets,
        ),
        patch.object(
            executor_service_module,
            "get_workspace_variables",
            new=AsyncMock(return_value={}),
        ),
        patch.object(
            executor_service_module,
            "project_secret_env",
            new=AsyncMock(return_value=SecretEnvProjection(env={}, mask_values=set())),
        ),
        patch(
            "tracecat.executor.activities.get_executor_backend",
            return_value=_StubBackend(_succeed),
        ),
    ):
        result, _ = await _run_with_workers(
            temporal_env,
            _run_args(max_attempts=1),
            executor_activities=[ExecutorActivities.execute_action_activity],
            task_queue=f"dive-secret-{uuid.uuid4()}",
        )

    assert result == InlineObject(data={"ok": "after-secret-blip"})
    assert secret_calls == 2
    assert backend_calls == 1


@pytest.mark.anyio
async def test_aws_sts_transport_error_before_start_recovers_via_not_started(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Transient AWS STS EndpointConnectionError during secret projection returns NotStarted."""
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False, raising=False
    )
    monkeypatch.setattr(object_module, "_object_storage", None)
    _configure_fast_not_started(monkeypatch)

    sts_calls = 0
    backend_calls = 0

    async def _flaky_project(**_kwargs: Any) -> SecretEnvProjection:
        nonlocal sts_calls
        sts_calls += 1
        if sts_calls == 1:
            raise EndpointConnectionError(
                endpoint_url="https://sts.us-east-1.amazonaws.com"
            )
        return SecretEnvProjection(env={}, mask_values=set())

    async def _succeed(*_args: Any) -> ExecutorResult:
        nonlocal backend_calls
        backend_calls += 1
        return ExecutorResultSuccess(result={"ok": "after-sts-blip"})

    with (
        patch.object(
            executor_service_module.registry_resolver,
            "prefetch_lock",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            executor_service_module.registry_resolver,
            "resolve_action",
            new=AsyncMock(return_value=_noop_action_impl()),
        ),
        patch.object(
            executor_service_module.registry_resolver,
            "collect_action_secrets_from_manifest",
            new=AsyncMock(return_value=[]),
        ),
        patch.object(
            executor_service_module.secrets_manager,
            "resolve_action_secrets",
            new=AsyncMock(return_value=ActionSecrets(values={})),
        ),
        patch.object(
            executor_service_module,
            "get_workspace_variables",
            new=AsyncMock(return_value={}),
        ),
        patch.object(
            executor_service_module,
            "project_secret_env",
            new=_flaky_project,
        ),
        patch(
            "tracecat.executor.activities.get_executor_backend",
            return_value=_StubBackend(_succeed),
        ),
    ):
        result, _ = await _run_with_workers(
            temporal_env,
            _run_args(max_attempts=1),
            executor_activities=[ExecutorActivities.execute_action_activity],
            task_queue=f"dive-sts-{uuid.uuid4()}",
        )

    assert result == InlineObject(data={"ok": "after-sts-blip"})
    assert sts_calls == 2
    assert backend_calls == 1


@pytest.mark.anyio
async def test_object_storage_endpoint_error_before_start_recovers_via_not_started(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S3 EndpointConnectionError while materializing trigger inputs before start should NotStarted.

    Fails on baseline: is_retryable_storage_transport_error() only matches
    HTTPClientError | ClientPayloadError, missing EndpointConnectionError
    (a botocore ConnectionError subclass), so materialize_context classifies it
    as STORAGE_MATERIALIZATION_INVALID_DATA (NON_RETRYABLE).
    """
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", True, raising=False
    )
    monkeypatch.setattr(
        config,
        "TRACECAT__RESULT_EXTERNALIZATION_THRESHOLD_BYTES",
        128 * 1024,
        raising=False,
    )
    monkeypatch.setattr(
        object_module,
        "_object_storage",
        S3ObjectStorage(bucket="test-bucket", threshold_bytes=128 * 1024),
    )
    _configure_fast_not_started(monkeypatch)

    payload_bytes = b'{"hello":"from-s3"}'
    sha256 = hashlib.sha256(payload_bytes).hexdigest()
    ext_trigger = ExternalObject(
        ref=ObjectRef(
            bucket="test-bucket",
            key=f"triggers/{sha256}.json",
            size_bytes=len(payload_bytes),
            sha256=sha256,
        ),
        typename="dict",
    )

    download_calls = 0

    async def _flaky_download(*, key: str, bucket: str) -> bytes:
        nonlocal download_calls
        download_calls += 1
        if download_calls <= 3:
            raise EndpointConnectionError(
                endpoint_url="https://s3.us-east-1.amazonaws.com"
            )
        return payload_bytes

    async def _succeed(*_args: Any) -> ExecutorResult:
        return ExecutorResultSuccess(result={"ok": "after-s3-read-blip"})

    with (
        patch.object(blob_module, "download_file", new=_flaky_download),
        patch(
            "tracecat.executor.activities.get_executor_backend",
            return_value=_StubBackend(_succeed),
        ),
        patch(
            "tracecat.executor.activities.dispatch_action",
            new=AsyncMock(return_value={"ok": "after-s3-read-blip"}),
        ),
    ):
        # Pass ExternalObject trigger directly; normalize_trigger_inputs_activity
        # is only called when input_schema is set, so materialize_context inside
        # execute_action_activity is the first S3 read.
        result, _ = await _run_with_workers(
            temporal_env,
            _run_args(max_attempts=1, trigger_inputs=ext_trigger),
            executor_activities=[ExecutorActivities.execute_action_activity],
            task_queue=f"dive-s3-read-{uuid.uuid4()}",
        )

    assert result == InlineObject(data={"ok": "after-s3-read-blip"})
    assert download_calls > 1


@pytest.mark.anyio
async def test_sandbox_startup_nsjail_255_before_workload_recovers_via_not_started(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """nsjail exit 255 with workload_started=False should return NotStarted on max_attempts=1.

    Fails on baseline: ctx.invocations_started is incremented in invoke_once()
    before backend.execute() runs, so pre-start SandboxInfrastructureError cannot
    return NotStarted and fails the workflow immediately on max_attempts=1.
    """
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False, raising=False
    )
    monkeypatch.setattr(
        config, "TRACECAT__LOCAL_REPOSITORY_ENABLED", True, raising=False
    )
    monkeypatch.setattr(object_module, "_object_storage", None)
    _configure_fast_not_started(monkeypatch)

    nsjail_calls = 0

    async def _flaky_nsjail(*, job_dir: Path, **_kwargs: Any) -> NsjailCompletedProcess:
        nonlocal nsjail_calls
        nsjail_calls += 1
        if nsjail_calls == 1:
            # nsjail failed to clone namespace / mount before launcher emitted marker
            return NsjailCompletedProcess(
                returncode=255,
                stdout=b"",
                stderr=b"",
                workload_started=False,
                nsjail_log=b"[E] clone_newuser failed: EPERM\n",
                nsjail_signaled=False,
            )
        (job_dir / "result.json").write_bytes(
            b'{"success": true, "result": {"ok": "sandbox-recovered"}}'
        )
        return NsjailCompletedProcess(
            returncode=0,
            stdout=b"",
            stderr=b"",
            workload_started=True,
            nsjail_log=b"",
            nsjail_signaled=False,
        )

    with (
        patch.object(
            executor_service_module.registry_resolver,
            "prefetch_lock",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            executor_service_module.registry_resolver,
            "resolve_action",
            new=AsyncMock(return_value=_noop_action_impl()),
        ),
        patch.object(
            executor_service_module.registry_resolver,
            "collect_action_secrets_from_manifest",
            new=AsyncMock(return_value=[]),
        ),
        patch.object(
            executor_service_module.secrets_manager,
            "resolve_action_secrets",
            new=AsyncMock(return_value=ActionSecrets(values={})),
        ),
        patch.object(
            executor_service_module,
            "get_workspace_variables",
            new=AsyncMock(return_value={}),
        ),
        patch.object(
            executor_service_module,
            "project_secret_env",
            new=AsyncMock(return_value=SecretEnvProjection(env={}, mask_values=set())),
        ),
        patch("tracecat.executor.action_runner.sandbox_cgroup", return_value=None),
        patch("tracecat.sandbox.executor.invoke_nsjail", new=_flaky_nsjail),
        patch(
            "tracecat.executor.activities.get_executor_backend",
            return_value=EphemeralBackend(),
        ),
    ):
        result, _ = await _run_with_workers(
            temporal_env,
            _run_args(max_attempts=1),
            executor_activities=[ExecutorActivities.execute_action_activity],
            task_queue=f"dive-sandbox-startup-{uuid.uuid4()}",
        )

    assert result == InlineObject(data={"ok": "sandbox-recovered"})
    assert nsjail_calls == 2


@pytest.mark.anyio
async def test_sandbox_drain_kill_after_workload_started_does_not_double_run(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """nsjail exit 137 (nsjail_signaled=True, workload_started=True) MUST NOT NotStarted-retry."""
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False, raising=False
    )
    monkeypatch.setattr(
        config, "TRACECAT__LOCAL_REPOSITORY_ENABLED", True, raising=False
    )
    monkeypatch.setattr(object_module, "_object_storage", None)
    _configure_fast_not_started(monkeypatch)

    nsjail_calls = 0

    async def _killed_mid_run(
        *, job_dir: Path, **_kwargs: Any
    ) -> NsjailCompletedProcess:
        nonlocal nsjail_calls
        nsjail_calls += 1
        return NsjailCompletedProcess(
            returncode=137,
            stdout=b"",
            stderr=b"",
            workload_started=True,
            nsjail_log=b"[I][2026] Server stops due to fatal signal (15) caught\n",
            nsjail_signaled=True,
        )

    with (
        patch.object(
            executor_service_module.registry_resolver,
            "prefetch_lock",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            executor_service_module.registry_resolver,
            "resolve_action",
            new=AsyncMock(return_value=_noop_action_impl()),
        ),
        patch.object(
            executor_service_module.registry_resolver,
            "collect_action_secrets_from_manifest",
            new=AsyncMock(return_value=[]),
        ),
        patch.object(
            executor_service_module.secrets_manager,
            "resolve_action_secrets",
            new=AsyncMock(return_value=ActionSecrets(values={})),
        ),
        patch.object(
            executor_service_module,
            "get_workspace_variables",
            new=AsyncMock(return_value={}),
        ),
        patch.object(
            executor_service_module,
            "project_secret_env",
            new=AsyncMock(return_value=SecretEnvProjection(env={}, mask_values=set())),
        ),
        patch("tracecat.executor.action_runner.sandbox_cgroup", return_value=None),
        patch("tracecat.sandbox.executor.invoke_nsjail", new=_killed_mid_run),
        patch(
            "tracecat.executor.activities.get_executor_backend",
            return_value=EphemeralBackend(),
        ),
    ):
        with pytest.raises(WorkflowFailureError) as exc_info:
            await _run_with_workers(
                temporal_env,
                _run_args(max_attempts=1),
                executor_activities=[ExecutorActivities.execute_action_activity],
                task_queue=f"dive-sandbox-midrun-{uuid.uuid4()}",
            )

    assert nsjail_calls == 1
    classifications = extract_error_classifications(exc_info.value)
    assert classifications
    assert classifications[0].owner is RuntimeErrorOwner.PLATFORM
    assert (
        classifications[0].kind
        is RuntimeErrorKind.EXECUTOR_SANDBOX_INFRASTRUCTURE_FAILED
    )


@pytest.mark.anyio
async def test_action_own_boto3_http_error_stays_user_owned(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An action's own botocore EndpointConnectionError / httpx error stays USER-owned."""
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False, raising=False
    )
    monkeypatch.setattr(object_module, "_object_storage", None)
    _configure_fast_not_started(monkeypatch)

    async def _action_fails_boto3(*_args: Any) -> ExecutorResult:
        return ExecutorResultFailure(
            error=ExecutorActionErrorInfo(
                type="EndpointConnectionError",
                message="Could not connect to the endpoint URL: https://s3.customer.internal",
                action_name="aws.s3.put_object",
                filename="aws_boto3.py",
                function="call_aws",
            )
        )

    with (
        patch.object(
            executor_service_module.registry_resolver,
            "prefetch_lock",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            executor_service_module.registry_resolver,
            "resolve_action",
            new=AsyncMock(return_value=_noop_action_impl()),
        ),
        patch.object(
            executor_service_module.registry_resolver,
            "collect_action_secrets_from_manifest",
            new=AsyncMock(return_value=[]),
        ),
        patch.object(
            executor_service_module.secrets_manager,
            "resolve_action_secrets",
            new=AsyncMock(return_value=ActionSecrets(values={})),
        ),
        patch.object(
            executor_service_module,
            "get_workspace_variables",
            new=AsyncMock(return_value={}),
        ),
        patch.object(
            executor_service_module,
            "project_secret_env",
            new=AsyncMock(return_value=SecretEnvProjection(env={}, mask_values=set())),
        ),
        patch(
            "tracecat.executor.activities.get_executor_backend",
            return_value=_StubBackend(_action_fails_boto3),
        ),
    ):
        with pytest.raises(WorkflowFailureError) as exc_info:
            await _run_with_workers(
                temporal_env,
                _run_args(max_attempts=1),
                executor_activities=[ExecutorActivities.execute_action_activity],
                task_queue=f"dive-user-boto3-{uuid.uuid4()}",
            )

    classifications = extract_error_classifications(exc_info.value)
    assert classifications
    assert classifications[0].owner is RuntimeErrorOwner.USER
    assert classifications[0].kind is RuntimeErrorKind.ACTION_EXECUTION_FAILED
    assert "EndpointConnectionError" in str(exc_info.value.cause)


@pytest.mark.anyio
async def test_worker_crash_heartbeat_timeout_classification(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Simulated worker crash (heartbeat timeout) retries once on max_attempts=1 and reports platform kind.

    Fails on baseline: terminal heartbeat timeout falls through to
    RUNTIME_UNCLASSIFIED instead of EXECUTOR_ACTIVITY_TIMED_OUT.
    """
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False, raising=False
    )
    monkeypatch.setattr(
        config, "TRACECAT__ACTIVITY_HEARTBEAT_TIMEOUT", 1, raising=False
    )
    monkeypatch.setattr(object_module, "_object_storage", None)

    calls = 0

    @activity.defn(name="execute_action_activity")
    async def _hang_without_heartbeat(
        _input: RunActionInput, _role: Role
    ) -> StoredObject:
        nonlocal calls
        calls += 1
        await asyncio.sleep(5)
        return InlineObject(data={})

    with pytest.raises(WorkflowFailureError) as exc_info:
        await _run_with_workers(
            temporal_env,
            _run_args(max_attempts=1, timeout=10),
            executor_activities=[_hang_without_heartbeat],
            task_queue=f"dive-hb-{uuid.uuid4()}",
        )

    assert calls == 2  # initial attempt + 1 heartbeat-timeout retry
    classifications = extract_error_classifications(exc_info.value)
    assert classifications
    assert classifications[0].owner is RuntimeErrorOwner.PLATFORM
    assert classifications[0].kind is RuntimeErrorKind.EXECUTOR_ACTIVITY_TIMED_OUT


@pytest.mark.anyio
async def test_result_save_endpoint_error_after_success_rescues_inline_and_persists(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S3 EndpointConnectionError during result save must not re-run action or lose <1 MiB result.

    Fails on baseline:
    1) EndpointConnectionError isn't matched by is_retryable_storage_transport_error,
       so _store_result_with_retry gives up on attempt 1 without retrying.
    2) execute_action_activity fails NON_RETRYABLE, losing the succeeded result.
    """
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", True, raising=False
    )
    monkeypatch.setattr(
        config,
        "TRACECAT__RESULT_EXTERNALIZATION_THRESHOLD_BYTES",
        1024,  # 1 KiB threshold so a 10 KiB payload externalizes
        raising=False,
    )
    monkeypatch.setattr(
        executor_activities_module,
        "RESULT_STORE_RETRY_DEADLINE_MARGIN_SECONDS",
        10_000.0,  # force in-activity retry budget exhaustion immediately
    )
    monkeypatch.setattr(
        object_module,
        "_object_storage",
        S3ObjectStorage(bucket="test-bucket", threshold_bytes=1024),
    )

    side_effects = 0
    upload_calls = 0
    stored_blobs: dict[str, bytes] = {}
    big_result = {"payload": "x" * 10_000}

    async def _side_effect_action(*_args: Any, **_kwargs: Any) -> dict[str, str]:
        nonlocal side_effects
        side_effects += 1
        return big_result

    async def _flaky_upload(
        *,
        content: bytes,
        key: str,
        bucket: str,
        content_type: str | None = None,
        **_kw: Any,
    ) -> None:
        nonlocal upload_calls
        upload_calls += 1
        if upload_calls <= 2:
            raise EndpointConnectionError(
                endpoint_url="https://s3.us-east-1.amazonaws.com"
            )
        stored_blobs[key] = content

    async def _download_from_store(*, key: str, bucket: str) -> bytes:
        return stored_blobs[key]

    with (
        patch.object(
            blob_module, "ensure_bucket_exists_once", new=AsyncMock(return_value=None)
        ),
        patch.object(blob_module, "upload_file", new=_flaky_upload),
        patch.object(blob_module, "download_file", new=_download_from_store),
        patch(
            "tracecat.executor.activities.get_executor_backend",
            return_value=object(),
        ),
        patch(
            "tracecat.executor.activities.dispatch_action",
            new=_side_effect_action,
        ),
    ):
        result, history = await _run_with_workers(
            temporal_env,
            _run_args(max_attempts=1, timeout=30),
            executor_activities=ExecutorActivities.get_activities(),
            task_queue=f"dive-persist-ep-{uuid.uuid4()}",
        )

    assert side_effects == 1  # action MUST NEVER double-run
    assert isinstance(result, ExternalObject)
    assert result.ref.key in stored_blobs
    assert upload_calls >= 3

    replay_result = await Replayer(
        workflows=[DSLWorkflow],
        workflow_runner=new_sandbox_runner(),
        data_converter=temporal_env.client.data_converter,
        interceptors=[RuntimeErrorAttributionInterceptor()],
    ).replay_workflow(history, raise_on_replay_failure=False)
    assert replay_result.replay_failure is None


@pytest.mark.anyio
async def test_result_save_http_client_error_past_deadline_rescues_inline_and_persists(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTPClientError past in-activity deadline rescues inline and persists via separate activity.

    Fails on baseline: execute_action_activity raises NON_RETRYABLE when the
    in-activity retry cutoff is reached.
    """
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", True, raising=False
    )
    monkeypatch.setattr(
        executor_activities_module,
        "RESULT_STORE_RETRY_DEADLINE_MARGIN_SECONDS",
        10_000.0,
    )
    monkeypatch.setattr(
        object_module,
        "_object_storage",
        S3ObjectStorage(bucket="test-bucket", threshold_bytes=1024),
    )

    side_effects = 0
    upload_calls = 0
    stored_blobs: dict[str, bytes] = {}
    big_result = {"payload": "y" * 10_000}

    async def _side_effect_action(*_args: Any, **_kwargs: Any) -> dict[str, str]:
        nonlocal side_effects
        side_effects += 1
        return big_result

    async def _flaky_upload(
        *,
        content: bytes,
        key: str,
        bucket: str,
        content_type: str | None = None,
        **_kw: Any,
    ) -> None:
        nonlocal upload_calls
        upload_calls += 1
        if upload_calls <= 2:
            raise HTTPClientError(error="connection reset during S3 outage")
        stored_blobs[key] = content

    async def _download_from_store(*, key: str, bucket: str) -> bytes:
        return stored_blobs[key]

    with (
        patch.object(
            blob_module, "ensure_bucket_exists_once", new=AsyncMock(return_value=None)
        ),
        patch.object(blob_module, "upload_file", new=_flaky_upload),
        patch.object(blob_module, "download_file", new=_download_from_store),
        patch(
            "tracecat.executor.activities.get_executor_backend",
            return_value=object(),
        ),
        patch(
            "tracecat.executor.activities.dispatch_action",
            new=_side_effect_action,
        ),
    ):
        result, _ = await _run_with_workers(
            temporal_env,
            _run_args(max_attempts=1, timeout=30),
            executor_activities=ExecutorActivities.get_activities(),
            task_queue=f"dive-persist-http-{uuid.uuid4()}",
        )

    assert side_effects == 1
    assert isinstance(result, ExternalObject)
    assert result.ref.key in stored_blobs


@pytest.mark.anyio
async def test_result_save_oversized_payload_fails_non_retryable_without_double_run(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Results larger than INLINE_RESULT_FALLBACK_MAX_BYTES fail NON_RETRYABLE cleanly."""
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", True, raising=False
    )
    monkeypatch.setattr(
        executor_activities_module,
        "RESULT_STORE_RETRY_DEADLINE_MARGIN_SECONDS",
        10_000.0,
    )
    monkeypatch.setattr(
        executor_activities_module,
        "INLINE_RESULT_FALLBACK_MAX_BYTES",
        5_000,  # cap at 5 KiB for fast test
    )
    monkeypatch.setattr(
        object_module,
        "_object_storage",
        S3ObjectStorage(bucket="test-bucket", threshold_bytes=1024),
    )

    side_effects = 0

    async def _side_effect_action(*_args: Any, **_kwargs: Any) -> dict[str, str]:
        nonlocal side_effects
        side_effects += 1
        return {"payload": "z" * 10_000}

    async def _always_fail_upload(**_kw: Any) -> None:
        raise EndpointConnectionError(endpoint_url="https://s3.us-east-1.amazonaws.com")

    with (
        patch.object(
            blob_module, "ensure_bucket_exists_once", new=AsyncMock(return_value=None)
        ),
        patch.object(blob_module, "upload_file", new=_always_fail_upload),
        patch(
            "tracecat.executor.activities.get_executor_backend",
            return_value=object(),
        ),
        patch(
            "tracecat.executor.activities.dispatch_action",
            new=_side_effect_action,
        ),
    ):
        with pytest.raises(WorkflowFailureError) as exc_info:
            await _run_with_workers(
                temporal_env,
                _run_args(max_attempts=3, timeout=30),
                executor_activities=ExecutorActivities.get_activities(),
                task_queue=f"dive-persist-oversized-{uuid.uuid4()}",
            )

    assert side_effects == 1  # NON_RETRYABLE even with max_attempts=3
    classifications = extract_error_classifications(exc_info.value)
    assert classifications
    assert classifications[0].owner is RuntimeErrorOwner.PLATFORM
    assert (
        classifications[0].kind
        is RuntimeErrorKind.STORAGE_PERSISTENCE_TRANSPORT_UNAVAILABLE
    )


@pytest.mark.anyio
async def test_persistent_fault_over_many_not_started_rounds(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A persistent pre-start fault loops across 6 NotStarted rounds without spending user attempts."""
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False, raising=False
    )
    monkeypatch.setattr(object_module, "_object_storage", None)
    _configure_fast_not_started(monkeypatch)

    seen_rounds: list[int] = []

    @activity.defn(name="execute_action_activity")
    async def _flaky_many_rounds(
        input: RunActionInput,
        _role: Role,
    ) -> StoredObject | NotStarted:
        seen_rounds.append(input.not_started_attempts)
        if input.not_started_attempts < 6:
            return NotStarted(attempt=activity.info().attempt)
        return InlineObject(data={"recovered_on_round": input.not_started_attempts})

    result, history = await _run_with_workers(
        temporal_env,
        _run_args(max_attempts=1),
        executor_activities=[_flaky_many_rounds],
        task_queue=f"dive-many-rounds-{uuid.uuid4()}",
    )

    assert result == InlineObject(data={"recovered_on_round": 6})
    assert seen_rounds == [0, 1, 2, 3, 4, 5, 6]

    replay_result = await Replayer(
        workflows=[DSLWorkflow],
        workflow_runner=new_sandbox_runner(),
        data_converter=temporal_env.client.data_converter,
        interceptors=[RuntimeErrorAttributionInterceptor()],
    ).replay_workflow(history, raise_on_replay_failure=False)
    assert replay_result.replay_failure is None


@pytest.mark.anyio
async def test_cancel_during_not_started_backoff(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling a workflow while it sleeps in NotStarted backoff stops cleanly without re-dispatch."""
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False, raising=False
    )
    monkeypatch.setattr(object_module, "_object_storage", None)
    monkeypatch.setattr(workflow_module, "NOT_STARTED_BACKOFF_BASE_SECONDS", 30.0)
    monkeypatch.setattr(workflow_module, "NOT_STARTED_BACKOFF_MAX_SECONDS", 30.0)

    first_returned = asyncio.Event()
    calls = 0

    @activity.defn(name="execute_action_activity")
    async def _always_not_started(
        _input: RunActionInput,
        _role: Role,
    ) -> StoredObject | NotStarted:
        nonlocal calls
        calls += 1
        first_returned.set()
        return NotStarted(attempt=1)

    task_queue = f"dive-cancel-backoff-{uuid.uuid4()}"
    run_args = _run_args(max_attempts=1)
    with ThreadPoolExecutor(max_workers=4) as executor:
        async with (
            Worker(
                client=temporal_env.client,
                task_queue=task_queue,
                activities=_dsl_activities(),
                workflows=[DSLWorkflow],
                workflow_runner=new_sandbox_runner(),
                interceptors=[RuntimeErrorAttributionInterceptor()],
                activity_executor=executor,
            ),
            Worker(
                client=temporal_env.client,
                task_queue=config.TRACECAT__EXECUTOR_QUEUE,
                activities=[_always_not_started],
            ),
        ):
            handle = await temporal_env.client.start_workflow(
                DSLWorkflow.run,
                run_args,
                id=generate_exec_id(run_args.wf_id),
                task_queue=task_queue,
                execution_timeout=timedelta(seconds=60),
            )
            await asyncio.wait_for(first_returned.wait(), timeout=15)
            # Let workflow enter the 30s backoff sleep, then cancel.
            await asyncio.sleep(0.2)
            await handle.cancel()
            with pytest.raises(WorkflowFailureError) as exc_info:
                await handle.result()

    assert isinstance(exc_info.value.cause, TemporalCancelledError)
    assert calls == 1
