"""Temporal tests for transient object-storage error retries on materialize and store."""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import AsyncGenerator, Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import orjson
import pytest
from aiohttp import ClientSSLError, ServerFingerprintMismatch, SocketTimeoutError
from aiohttp.client_reqrep import ConnectionKey
from botocore.exceptions import (
    ClientError,
    ConnectTimeoutError,
    EndpointConnectionError,
    IncompleteReadError,
    ReadTimeoutError,
    SSLError,
)
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from tracecat import config
from tracecat.auth.types import Role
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
from tracecat.executor.activities import ExecutorActivities
from tracecat.identifiers import OrganizationID
from tracecat.identifiers.workflow import WorkflowUUID, generate_exec_id
from tracecat.registry.lock.types import RegistryLock
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorKind,
    RuntimeErrorOwner,
)
from tracecat.storage import blob as blob_module
from tracecat.storage import object as object_module
from tracecat.storage import utils as storage_utils_module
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

_ENDPOINT_URL = "https://s3.us-east-1.amazonaws.com"
_CONN_KEY = ConnectionKey(
    "s3.us-east-1.amazonaws.com", 443, True, True, None, None, None
)


def _activity_name(activity_def: object) -> str:
    # Temporal attaches activity metadata dynamically via @activity.defn.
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


@pytest.fixture(scope="module")
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
async def temporal_env() -> AsyncGenerator[WorkflowEnvironment, None]:
    async with await WorkflowEnvironment.start_local(
        data_converter=get_data_converter(compression_enabled=False),
        search_attributes=[TemporalSearchAttr.ERROR_OWNER.key],
        dev_server_log_level="error",
    ) as environment:
        yield environment


def _run_args(
    *,
    max_attempts: int,
    trigger_inputs: StoredObject | None = None,
) -> DSLRunArgs:
    return DSLRunArgs(
        role=Role(
            type="service",
            service_id="tracecat-runner",
            organization_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
        ),
        wf_id=WorkflowUUID.new_uuid4(),
        dsl=DSLInput(
            title="storage-transport-retry-test",
            description="Inject object-storage failures on materialize and store",
            entrypoint=DSLEntrypoint(ref="step_a"),
            actions=[
                ActionStatement(
                    ref="step_a",
                    action="core.noop",
                    args={"value": "hello"},
                    retry_policy=ActionRetryPolicy(
                        max_attempts=max_attempts, timeout=30
                    ),
                )
            ],
        ),
        trigger_inputs=trigger_inputs or InlineObject(data={"hello": "world"}),
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "test"},
            actions={"core.noop": "tracecat_registry"},
        ),
        time_anchor=datetime(2026, 1, 1, tzinfo=UTC),
    )


def _ssl_error_with_aiohttp_context() -> SSLError:
    """Build the exact exception chain aiobotocore raises on TLS failure."""
    try:
        try:
            raise ClientSSLError(_CONN_KEY, OSError("certificate verify failed"))
        except ClientSSLError as cause:
            raise SSLError(endpoint_url=_ENDPOINT_URL, error=cause)  # noqa: B904
    except SSLError as exc:
        return exc


def _endpoint_error_wrapping_fingerprint_mismatch() -> EndpointConnectionError:
    """Build the aiobotocore chain when ServerFingerprintMismatch hits ClientConnectionError."""
    try:
        try:
            raise ServerFingerprintMismatch(
                b"expected", b"got", "s3.us-east-1.amazonaws.com", 443
            )
        except ServerFingerprintMismatch as cause:
            raise EndpointConnectionError(endpoint_url=_ENDPOINT_URL) from cause
    except EndpointConnectionError as exc:
        return exc


def _s3_client_error(
    status_code: int, code: str, operation: str = "GetObject"
) -> ClientError:
    return ClientError(
        error_response={
            "ResponseMetadata": {
                "RequestId": "test-request-id",
                "HostId": "test-host-id",
                "HTTPStatusCode": status_code,
                "HTTPHeaders": {},
                "RetryAttempts": 0,
            },
            "Error": {"Code": code, "Message": code},
        },
        operation_name=operation,
    )


_RETRYABLE_STORAGE_FAULTS: list[Any] = [
    pytest.param(
        lambda: EndpointConnectionError(endpoint_url=_ENDPOINT_URL),
        id="endpoint-connection",
    ),
    pytest.param(
        lambda: ConnectTimeoutError(endpoint_url=_ENDPOINT_URL),
        id="connect-timeout",
    ),
    pytest.param(
        lambda: ReadTimeoutError(endpoint_url=_ENDPOINT_URL),
        id="read-timeout",
    ),
    pytest.param(
        lambda: SocketTimeoutError("Socket read timeout"),
        id="socket-read-timeout",
    ),
    pytest.param(
        lambda: IncompleteReadError(actual_bytes=16, expected_bytes=128),
        id="incomplete-read",
    ),
    pytest.param(
        lambda: _s3_client_error(503, "ServiceUnavailable"),
        id="s3-503-service-unavailable",
    ),
    pytest.param(
        lambda: _s3_client_error(500, "InternalError"),
        id="s3-500-internal-error",
    ),
]

_NON_RETRYABLE_STORAGE_FAULTS: list[Any] = [
    pytest.param(
        _ssl_error_with_aiohttp_context,
        id="ssl-error-with-aiohttp-context",
    ),
    pytest.param(
        _endpoint_error_wrapping_fingerprint_mismatch,
        id="endpoint-error-wrapping-fingerprint-mismatch",
    ),
    pytest.param(
        lambda: _s3_client_error(403, "AccessDenied"),
        id="s3-403-access-denied",
    ),
    pytest.param(
        lambda: _s3_client_error(501, "NotImplemented"),
        id="s3-501-not-implemented",
    ),
]


async def _execute_workflow(
    temporal_env: WorkflowEnvironment,
    run_args: DSLRunArgs,
) -> Any:
    task_queue = f"storage-retry-dsl-{uuid.uuid4()}"
    with ThreadPoolExecutor(max_workers=2) as executor:
        async with (
            Worker(
                client=temporal_env.client,
                task_queue=task_queue,
                activities=[
                    _disable_workflow_concurrency_limits,
                    _unlimited_run_limits,
                    resolve_time_anchor_activity,
                    _no_error_handler,
                    DSLActivities.compile_dsl_dependencies_activity,
                ],
                workflows=[DSLWorkflow],
                workflow_runner=new_sandbox_runner(),
                interceptors=[RuntimeErrorAttributionInterceptor()],
                activity_executor=executor,
            ),
            Worker(
                client=temporal_env.client,
                task_queue=config.TRACECAT__EXECUTOR_QUEUE,
                activities=[ExecutorActivities.execute_action_activity],
            ),
        ):
            handle = await temporal_env.client.start_workflow(
                DSLWorkflow.run,
                run_args,
                id=generate_exec_id(run_args.wf_id),
                task_queue=task_queue,
                execution_timeout=timedelta(seconds=180),
            )
            return await handle.result()


def _configure_s3_storage(
    monkeypatch: pytest.MonkeyPatch, *, threshold_bytes: int
) -> None:
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", True, raising=False
    )
    monkeypatch.setattr(
        config,
        "TRACECAT__RESULT_EXTERNALIZATION_THRESHOLD_BYTES",
        threshold_bytes,
        raising=False,
    )
    monkeypatch.setattr(
        config, "TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL", 0, raising=False
    )
    monkeypatch.setattr(
        object_module,
        "_object_storage",
        S3ObjectStorage(bucket="test-bucket", threshold_bytes=threshold_bytes),
    )


@pytest.mark.anyio
@pytest.mark.parametrize("error_factory", _RETRYABLE_STORAGE_FAULTS)
async def test_materialize_retries_transient_s3_errors(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    error_factory: Callable[[], Exception],
) -> None:
    """Transient S3 errors during materialize retry in-activity and via Temporal."""
    _configure_s3_storage(monkeypatch, threshold_bytes=128 * 1024)
    monkeypatch.setattr(
        storage_utils_module, "STORAGE_TRANSPORT_RETRY_BASE_DELAY_SECONDS", 0
    )

    nonce = str(uuid.uuid4())
    payload_bytes = orjson.dumps({"nonce": nonce})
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
    dispatch_calls = 0
    received_triggers: list[object] = []

    async def _flaky_download(*, key: str, bucket: str) -> bytes:
        del key, bucket
        nonlocal download_calls
        download_calls += 1
        # Fail 4 times (> STORAGE_TRANSPORT_RETRY_ATTEMPTS=3) so attempt 1
        # exhausts in-activity retries and exercises Temporal retry on attempt 2.
        if download_calls <= 4:
            raise error_factory()
        return payload_bytes

    async def _dispatch(
        *, backend: object, input: RunActionInput, max_concurrency: int | None = None
    ) -> dict[str, str]:
        del backend, max_concurrency
        nonlocal dispatch_calls
        dispatch_calls += 1
        received_triggers.append(input.exec_context.get("TRIGGER"))
        return {"ok": "materialized"}

    with (
        patch.object(blob_module, "download_file", new=_flaky_download),
        patch(
            "tracecat.executor.activities.get_executor_backend", return_value=object()
        ),
        patch("tracecat.executor.activities.dispatch_action", new=_dispatch),
    ):
        result = await _execute_workflow(
            temporal_env,
            _run_args(max_attempts=2, trigger_inputs=ext_trigger),
        )

    assert isinstance(result, InlineObject)
    assert received_triggers == [{"nonce": nonce}]
    assert download_calls == 5
    assert dispatch_calls == 1


@pytest.mark.anyio
@pytest.mark.parametrize("error_factory", _RETRYABLE_STORAGE_FAULTS)
async def test_store_result_retries_transient_s3_errors_without_double_run(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    error_factory: Callable[[], Exception],
) -> None:
    """Transient S3 errors during result store retry in-activity without re-running."""
    _configure_s3_storage(monkeypatch, threshold_bytes=1024)
    monkeypatch.setattr(
        executor_activities_module, "RESULT_STORE_RETRY_INITIAL_DELAY_SECONDS", 0.01
    )
    monkeypatch.setattr(
        executor_activities_module, "RESULT_STORE_RETRY_MAX_DELAY_SECONDS", 0.05
    )

    dispatch_calls = 0
    upload_calls = 0
    stored_blobs: dict[str, bytes] = {}
    large_result = {"payload": "x" * 2048}

    async def _dispatch(*_args: Any, **_kwargs: Any) -> dict[str, str]:
        nonlocal dispatch_calls
        dispatch_calls += 1
        return large_result

    async def _flaky_upload(
        *,
        content: bytes,
        key: str,
        bucket: str,
        content_type: str | None = None,
        **_kwargs: Any,
    ) -> None:
        del bucket, content_type
        nonlocal upload_calls
        upload_calls += 1
        if upload_calls <= 2:
            raise error_factory()
        stored_blobs[key] = content

    with (
        patch.object(
            blob_module, "ensure_bucket_exists_once", new=AsyncMock(return_value=None)
        ),
        patch.object(blob_module, "upload_file", new=_flaky_upload),
        patch(
            "tracecat.executor.activities.get_executor_backend", return_value=object()
        ),
        patch("tracecat.executor.activities.dispatch_action", new=_dispatch),
    ):
        result = await _execute_workflow(temporal_env, _run_args(max_attempts=1))

    assert isinstance(result, InlineObject)
    assert dispatch_calls == 1
    assert upload_calls == 3
    assert len(stored_blobs) == 1
    assert orjson.loads(next(iter(stored_blobs.values()))) == large_result


@pytest.mark.anyio
@pytest.mark.parametrize("error_factory", _NON_RETRYABLE_STORAGE_FAULTS)
async def test_materialize_does_not_retry_non_retryable_s3_errors(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    error_factory: Callable[[], Exception],
) -> None:
    """TLS errors and permanent S3 4xx/501 errors fail materialize immediately."""
    _configure_s3_storage(monkeypatch, threshold_bytes=128 * 1024)
    monkeypatch.setattr(
        storage_utils_module, "STORAGE_TRANSPORT_RETRY_BASE_DELAY_SECONDS", 0
    )

    payload_bytes = f'{{"nonce":"{uuid.uuid4()}"}}'.encode()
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
    dispatch_calls = 0

    async def _failing_download(*, key: str, bucket: str) -> bytes:
        del key, bucket
        nonlocal download_calls
        download_calls += 1
        raise error_factory()

    async def _dispatch(*_args: Any, **_kwargs: Any) -> dict[str, str]:
        nonlocal dispatch_calls
        dispatch_calls += 1
        return {"ok": "unreachable"}

    with (
        patch.object(blob_module, "download_file", new=_failing_download),
        patch(
            "tracecat.executor.activities.get_executor_backend", return_value=object()
        ),
        patch("tracecat.executor.activities.dispatch_action", new=_dispatch),
        pytest.raises(WorkflowFailureError) as exc_info,
    ):
        await _execute_workflow(
            temporal_env,
            _run_args(max_attempts=2, trigger_inputs=ext_trigger),
        )

    assert download_calls == 1
    assert dispatch_calls == 0
    classifications = extract_error_classifications(exc_info.value)
    assert classifications
    assert classifications[0].owner is RuntimeErrorOwner.PLATFORM
    assert (
        classifications[0].kind is RuntimeErrorKind.STORAGE_MATERIALIZATION_INVALID_DATA
    )
    assert classifications[0].retry_disposition is RetryDisposition.NON_RETRYABLE


@pytest.mark.anyio
@pytest.mark.parametrize("error_factory", _NON_RETRYABLE_STORAGE_FAULTS)
async def test_store_result_does_not_retry_non_retryable_s3_errors(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    error_factory: Callable[[], Exception],
) -> None:
    """TLS errors and permanent S3 4xx/501 errors fail result store immediately."""
    _configure_s3_storage(monkeypatch, threshold_bytes=1024)
    monkeypatch.setattr(
        executor_activities_module, "RESULT_STORE_RETRY_INITIAL_DELAY_SECONDS", 0.01
    )

    dispatch_calls = 0
    upload_calls = 0

    async def _dispatch(*_args: Any, **_kwargs: Any) -> dict[str, str]:
        nonlocal dispatch_calls
        dispatch_calls += 1
        return {"payload": "x" * 2048}

    async def _failing_upload(*_args: Any, **_kwargs: Any) -> None:
        nonlocal upload_calls
        upload_calls += 1
        raise error_factory()

    with (
        patch.object(
            blob_module, "ensure_bucket_exists_once", new=AsyncMock(return_value=None)
        ),
        patch.object(blob_module, "upload_file", new=_failing_upload),
        patch(
            "tracecat.executor.activities.get_executor_backend", return_value=object()
        ),
        patch("tracecat.executor.activities.dispatch_action", new=_dispatch),
        pytest.raises(WorkflowFailureError) as exc_info,
    ):
        await _execute_workflow(temporal_env, _run_args(max_attempts=1))

    assert dispatch_calls == 1
    assert upload_calls == 1
    classifications = extract_error_classifications(exc_info.value)
    assert classifications
    assert classifications[0].owner is RuntimeErrorOwner.PLATFORM
    assert classifications[0].kind is RuntimeErrorKind.RUNTIME_UNCLASSIFIED
    assert classifications[0].retry_disposition is RetryDisposition.NON_RETRYABLE
