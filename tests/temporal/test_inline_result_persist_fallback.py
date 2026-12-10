"""Temporal failure-injection tests for inline result persistence fallback.

Invariants proven end to end against a real Temporal server:
- When in-activity result storage gives up on a transient transport error and
  ``TRACECAT__RESULT_INLINE_PERSIST_FALLBACK_ENABLED`` is enabled, the activity
  returns ``PendingResultPersistence`` (<= 1 MiB) and ``DSLWorkflow`` persists
  it via the write-only ``persist_action_result_activity`` without re-running
  the action (``side_effects == 1``).
- The config flag defaults to ``False``, preserving fail-fast behavior during
  the initial rolling deploy.
- Payloads above ``INLINE_RESULT_FALLBACK_MAX_BYTES`` fail ``NON_RETRYABLE``
  with ``STORAGE_PERSISTENCE_TRANSPORT_UNAVAILABLE`` without double-running.
- Non-transport errors in ``persist_action_result_activity`` fail fast without
  re-running ``execute_action_activity``.
- Replay is safe with no patch marker: pre-deploy histories replay with the
  flag enabled, and post-deploy histories replay with the flag enabled or
  rolled back to disabled.
- With ``TEMPORAL__PAYLOAD_ENCRYPTION_ENABLED=True``, the inline fallback
  payload, persist input, and persisted ``ExternalObject`` all round-trip and
  encrypt under the workspace scope (never global scope).
- ``WorkflowExecutionsService`` readers handle ``PendingResultPersistence``
  both before and after ``persist_action_result_activity`` completes while
  enforcing ``mask_output``.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator, Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import orjson
import pytest
from botocore.exceptions import HTTPClientError
from temporalio import activity
from temporalio.api.enums.v1 import EventType
from temporalio.api.history.v1 import HistoryEvent
from temporalio.client import WorkflowFailureError, WorkflowHandle, WorkflowHistory
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from tracecat import config
from tracecat.auth.types import Role
from tracecat.contexts import ctx_role
from tracecat.dsl._converter import get_data_converter
from tracecat.dsl.action import DSLActivities
from tracecat.dsl.common import DSLEntrypoint, DSLInput, DSLRunArgs
from tracecat.dsl.init_activities import (
    RunLimitsSnapshot,
    resolve_run_limits_activity,
    resolve_workflow_concurrency_limits_enabled_activity,
)
from tracecat.dsl.interceptor import RuntimeErrorAttributionInterceptor
from tracecat.dsl.schemas import ActionRetryPolicy, ActionStatement
from tracecat.dsl.worker import new_sandbox_runner
from tracecat.dsl.workflow import DSLWorkflow
from tracecat.executor import activities as executor_activities_module
from tracecat.executor.activities import ExecutorActivities
from tracecat.identifiers import OrganizationID
from tracecat.identifiers.workflow import (
    WorkflowExecutionID,
    WorkflowUUID,
    generate_exec_id,
)
from tracecat.registry.lock.types import RegistryLock
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorKind,
    RuntimeErrorOwner,
)
from tracecat.storage import blob as blob_module
from tracecat.storage import object as object_module
from tracecat.storage.backends.s3 import S3ObjectStorage
from tracecat.storage.object import (
    ExternalObject,
    InlineObject,
    StoredObjectValidator,
)
from tracecat.temporal.codec import (
    TRACECAT_TEMPORAL_ENCODING,
    reset_temporal_payload_codec_cache,
    reset_temporal_payload_secret_cache,
)
from tracecat.temporal.errors import extract_error_classifications
from tracecat.workflow.executions.common import (
    schedules_executor_action,
    schedules_persist_action_result,
)
from tracecat.workflow.executions.enums import (
    TemporalSearchAttr,
    WorkflowEventType,
    WorkflowExecutionEventStatus,
)
from tracecat.workflow.executions.service import (
    REDACTED_ACTION_RESULT,
    WorkflowExecutionResultMaskedError,
    WorkflowExecutionsService,
)
from tracecat.workflow.management.management import WorkflowsManagementService
from tracecat.workflow.management.schemas import GetErrorHandlerWorkflowIDActivityInputs

pytestmark = [pytest.mark.temporal, pytest.mark.integration]

_WORKSPACE_ID = uuid.UUID("11111111-2222-4333-8444-555555555555")
_ORG_ID = OrganizationID("22222222-3333-4444-8555-666666666666")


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
async def _no_error_handler(_input: GetErrorHandlerWorkflowIDActivityInputs) -> None:
    return None


def _dsl_activities() -> list[Callable[..., Any]]:
    return [
        DSLActivities.compile_dsl_dependencies_activity,
        _disable_workflow_concurrency_limits,
        _unlimited_run_limits,
        _no_error_handler,
    ]


def _role() -> Role:
    return Role(
        type="service",
        service_id="tracecat-executor",
        user_id=str(uuid.UUID("33333333-4444-4555-8666-777777777777")),
        workspace_id=_WORKSPACE_ID,
        organization_id=_ORG_ID,
    )


def _run_args(
    *,
    max_attempts: int = 1,
    timeout: int = 30,
    mask_output: bool = False,
) -> DSLRunArgs:
    wf_id = WorkflowUUID.new(uuid.uuid4())
    action = ActionStatement(
        ref="step_one",
        action="core.http_request",
        args={"url": "https://example.invalid"},
        mask_output=mask_output,
        retry_policy=ActionRetryPolicy(max_attempts=max_attempts, timeout=timeout),
    )
    return DSLRunArgs(
        wf_id=wf_id,
        role=_role(),
        dsl=DSLInput(
            title="inline-persist-test",
            description="Test workflow for inline result persistence fallback",
            entrypoint=DSLEntrypoint(ref="step_one"),
            actions=[action],
        ),
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "test"},
            actions={"core.http_request": "tracecat_registry"},
        ),
        time_anchor=datetime(2026, 12, 10, tzinfo=UTC),
    )


async def _run_with_workers(
    temporal_env: WorkflowEnvironment,
    run_args: DSLRunArgs,
    *,
    executor_activities: list[Callable[..., Any]],
    task_queue: str,
) -> tuple[Any, WorkflowHistory, WorkflowExecutionID]:
    wf_exec_id = generate_exec_id(run_args.wf_id)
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
                activity_executor=executor,
            ),
        ):
            handle = await temporal_env.client.start_workflow(
                DSLWorkflow.run,
                run_args,
                id=wf_exec_id,
                task_queue=task_queue,
                execution_timeout=timedelta(seconds=60),
            )
            raw_result = await handle.result()
            history = await handle.fetch_history()
            assert isinstance(raw_result, InlineObject)
            step_stored = StoredObjectValidator.validate_python(
                raw_result.data["ACTIONS"]["step_one"]["result"]
            )
            return step_stored, history, wf_exec_id


@pytest.fixture
async def temporal_env(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[WorkflowEnvironment, None]:
    monkeypatch.setattr(config, "TRACECAT__WORKFLOW_RETURN_STRATEGY", "context")
    async with await WorkflowEnvironment.start_local(
        data_converter=get_data_converter(compression_enabled=False),
        search_attributes=[TemporalSearchAttr.ERROR_OWNER.key],
        dev_server_log_level="error",
    ) as env:
        yield env


@pytest.mark.anyio
async def test_result_save_http_client_error_past_deadline_rescues_inline_and_persists(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTPClientError past in-activity deadline rescues inline and persists via separate activity.

    Fails on main: execute_action_activity raises NON_RETRYABLE when the
    in-activity retry cutoff is reached, dropping the completed action result.
    """
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", True, raising=False
    )
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_INLINE_PERSIST_FALLBACK_ENABLED", True, raising=False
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
    big_result: dict[str, str] = {"payload": "y" * 10_000}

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
        result, history, _ = await _run_with_workers(
            temporal_env,
            _run_args(max_attempts=1, timeout=30),
            executor_activities=ExecutorActivities.get_activities(),
            task_queue=f"inline-persist-http-{uuid.uuid4()}",
        )

    assert side_effects == 1
    assert upload_calls == 3
    assert isinstance(result, ExternalObject)
    assert result.ref.key in stored_blobs
    assert orjson.loads(stored_blobs[result.ref.key]) == big_result
    assert any(schedules_persist_action_result(ev) for ev in history.events)


@pytest.mark.anyio
async def test_inline_fallback_disabled_by_default_preserves_fail_fast(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the rollout flag at its default False, storage exhaustion still fails NON_RETRYABLE."""
    assert config.TRACECAT__RESULT_INLINE_PERSIST_FALLBACK_ENABLED is False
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

    async def _side_effect_action(*_args: Any, **_kwargs: Any) -> dict[str, str]:
        nonlocal side_effects
        side_effects += 1
        return {"payload": "a" * 10_000}

    async def _always_fail_upload(**_kw: Any) -> None:
        raise HTTPClientError(error="storage outage while flag is off")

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
                task_queue=f"inline-persist-off-{uuid.uuid4()}",
            )

    assert side_effects == 1
    classifications = extract_error_classifications(exc_info.value)
    assert classifications
    assert classifications[0].owner is RuntimeErrorOwner.PLATFORM
    assert (
        classifications[0].kind
        is RuntimeErrorKind.STORAGE_PERSISTENCE_TRANSPORT_UNAVAILABLE
    )
    assert classifications[0].retry_disposition is RetryDisposition.NON_RETRYABLE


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
        config, "TRACECAT__RESULT_INLINE_PERSIST_FALLBACK_ENABLED", True, raising=False
    )
    monkeypatch.setattr(
        executor_activities_module,
        "RESULT_STORE_RETRY_DEADLINE_MARGIN_SECONDS",
        10_000.0,
    )
    monkeypatch.setattr(
        executor_activities_module,
        "INLINE_RESULT_FALLBACK_MAX_BYTES",
        5_000,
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
        raise HTTPClientError(error="persistent S3 outage")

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
                task_queue=f"inline-persist-oversized-{uuid.uuid4()}",
            )

    assert side_effects == 1
    classifications = extract_error_classifications(exc_info.value)
    assert classifications
    assert classifications[0].owner is RuntimeErrorOwner.PLATFORM
    assert (
        classifications[0].kind
        is RuntimeErrorKind.STORAGE_PERSISTENCE_TRANSPORT_UNAVAILABLE
    )
    assert classifications[0].retry_disposition is RetryDisposition.NON_RETRYABLE


@pytest.mark.anyio
async def test_persist_activity_non_transport_error_fails_fast_without_re_running_action(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-transport errors inside persist_action_result_activity fail fast without re-running the action."""
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", True, raising=False
    )
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_INLINE_PERSIST_FALLBACK_ENABLED", True, raising=False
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

    async def _side_effect_action(*_args: Any, **_kwargs: Any) -> dict[str, str]:
        nonlocal side_effects
        side_effects += 1
        return {"payload": "p" * 10_000}

    async def _transport_then_permission_denied(**_kw: Any) -> None:
        nonlocal upload_calls
        upload_calls += 1
        if upload_calls == 1:
            raise HTTPClientError(error="transient blip in execute_action_activity")
        raise PermissionError("AccessDenied on bucket")

    with (
        patch.object(
            blob_module, "ensure_bucket_exists_once", new=AsyncMock(return_value=None)
        ),
        patch.object(blob_module, "upload_file", new=_transport_then_permission_denied),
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
                task_queue=f"inline-persist-non-transport-{uuid.uuid4()}",
            )

    # Action ran once; persist activity failed fast on attempt 1 (2 total upload calls).
    assert side_effects == 1
    assert upload_calls == 2
    classifications = extract_error_classifications(exc_info.value)
    assert classifications
    assert classifications[0].owner is RuntimeErrorOwner.PLATFORM
    assert classifications[0].kind is RuntimeErrorKind.RUNTIME_UNCLASSIFIED
    assert classifications[0].retry_disposition is RetryDisposition.NON_RETRYABLE


@pytest.mark.anyio
async def test_persist_activity_failure_bypasses_action_error_edge(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A permanent persistence failure must fail the workflow, never take the action's .error edge."""
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", True, raising=False
    )
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_INLINE_PERSIST_FALLBACK_ENABLED", True, raising=False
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

    executed_refs: list[str] = []
    upload_calls = 0

    async def _dispatch_with_tracking(*_args: Any, **kwargs: Any) -> dict[str, str]:
        run_input = kwargs["input"]
        executed_refs.append(run_input.task.ref)
        return {"payload": "p" * 10_000}

    async def _transport_then_permission_denied(**_kw: Any) -> None:
        nonlocal upload_calls
        upload_calls += 1
        if upload_calls == 1:
            raise HTTPClientError(error="transient blip in execute_action_activity")
        raise PermissionError("AccessDenied on bucket")

    wf_id = WorkflowUUID.new(uuid.uuid4())
    run_args = DSLRunArgs(
        wf_id=wf_id,
        role=_role(),
        dsl=DSLInput(
            title="inline-persist-error-edge-test",
            description="Verify persistence failure bypasses action .error edge",
            entrypoint=DSLEntrypoint(ref="step_one"),
            actions=[
                ActionStatement(
                    ref="step_one",
                    action="core.http_request",
                    args={"url": "https://example.invalid"},
                    retry_policy=ActionRetryPolicy(max_attempts=1, timeout=30),
                ),
                ActionStatement(
                    ref="on_error",
                    action="core.http_request",
                    args={"url": "https://fallback.invalid"},
                    depends_on=["step_one.error"],
                    retry_policy=ActionRetryPolicy(max_attempts=1, timeout=30),
                ),
            ],
        ),
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "test"},
            actions={"core.http_request": "tracecat_registry"},
        ),
        time_anchor=datetime(2026, 12, 10, tzinfo=UTC),
    )

    with (
        patch.object(
            blob_module, "ensure_bucket_exists_once", new=AsyncMock(return_value=None)
        ),
        patch.object(blob_module, "upload_file", new=_transport_then_permission_denied),
        patch(
            "tracecat.executor.activities.get_executor_backend",
            return_value=object(),
        ),
        patch(
            "tracecat.executor.activities.dispatch_action",
            new=_dispatch_with_tracking,
        ),
    ):
        with pytest.raises(WorkflowFailureError) as exc_info:
            await _run_with_workers(
                temporal_env,
                run_args,
                executor_activities=ExecutorActivities.get_activities(),
                task_queue=f"inline-persist-error-edge-{uuid.uuid4()}",
            )

    assert executed_refs == ["step_one"]
    assert upload_calls == 2
    classifications = extract_error_classifications(exc_info.value)
    assert classifications
    assert classifications[0].owner is RuntimeErrorOwner.PLATFORM
    assert classifications[0].kind is RuntimeErrorKind.RUNTIME_UNCLASSIFIED
    assert classifications[0].retry_disposition is RetryDisposition.NON_RETRYABLE


@pytest.mark.anyio
async def test_replay_safety_pre_deploy_and_post_deploy_histories(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prove no patch marker is needed for pre-deploy or post-deploy replay.

    1. A history recorded with the flag OFF (normal ExternalObject) replays
       cleanly when the flag is flipped ON.
    2. A history recorded with the flag ON (PendingResultPersistence +
       persist_action_result_activity) replays cleanly with the flag ON and
       even if the flag is later rolled back to OFF.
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

    stored_blobs: dict[str, bytes] = {}
    big_result: dict[str, str] = {"payload": "r" * 10_000}

    async def _action(*_args: Any, **_kwargs: Any) -> dict[str, str]:
        return big_result

    async def _ok_upload(*, content: bytes, key: str, **_kw: Any) -> None:
        stored_blobs[key] = content

    # 1. Record pre-deploy history (flag OFF, normal ExternalObject return).
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_INLINE_PERSIST_FALLBACK_ENABLED", False, raising=False
    )
    with (
        patch.object(
            blob_module, "ensure_bucket_exists_once", new=AsyncMock(return_value=None)
        ),
        patch.object(blob_module, "upload_file", new=_ok_upload),
        patch(
            "tracecat.executor.activities.get_executor_backend",
            return_value=object(),
        ),
        patch("tracecat.executor.activities.dispatch_action", new=_action),
    ):
        pre_result, pre_history, _ = await _run_with_workers(
            temporal_env,
            _run_args(max_attempts=1, timeout=30),
            executor_activities=ExecutorActivities.get_activities(),
            task_queue=f"inline-persist-pre-{uuid.uuid4()}",
        )
    assert isinstance(pre_result, ExternalObject)
    assert not any(schedules_persist_action_result(ev) for ev in pre_history.events)

    # Replay pre-deploy history with flag ON.
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_INLINE_PERSIST_FALLBACK_ENABLED", True, raising=False
    )
    pre_replay = await Replayer(
        workflows=[DSLWorkflow],
        workflow_runner=new_sandbox_runner(),
        data_converter=temporal_env.client.data_converter,
        interceptors=[RuntimeErrorAttributionInterceptor()],
    ).replay_workflow(pre_history, raise_on_replay_failure=False)
    assert pre_replay.replay_failure is None

    # 2. Record post-deploy history (flag ON, fallback + persist activity).
    attempts = 0

    async def _fail_once_upload(*, content: bytes, key: str, **_kw: Any) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise HTTPClientError(error="outage")
        stored_blobs[key] = content

    with (
        patch.object(
            blob_module, "ensure_bucket_exists_once", new=AsyncMock(return_value=None)
        ),
        patch.object(blob_module, "upload_file", new=_fail_once_upload),
        patch(
            "tracecat.executor.activities.get_executor_backend",
            return_value=object(),
        ),
        patch("tracecat.executor.activities.dispatch_action", new=_action),
    ):
        post_result, post_history, _ = await _run_with_workers(
            temporal_env,
            _run_args(max_attempts=1, timeout=30),
            executor_activities=ExecutorActivities.get_activities(),
            task_queue=f"inline-persist-post-{uuid.uuid4()}",
        )
    assert isinstance(post_result, ExternalObject)
    assert any(schedules_persist_action_result(ev) for ev in post_history.events)

    # Replay post-deploy history with flag ON and rolled back to OFF.
    for flag_value in (True, False):
        monkeypatch.setattr(
            config,
            "TRACECAT__RESULT_INLINE_PERSIST_FALLBACK_ENABLED",
            flag_value,
            raising=False,
        )
        post_replay = await Replayer(
            workflows=[DSLWorkflow],
            workflow_runner=new_sandbox_runner(),
            data_converter=temporal_env.client.data_converter,
            interceptors=[RuntimeErrorAttributionInterceptor()],
        ).replay_workflow(post_history, raise_on_replay_failure=False)
        assert post_replay.replay_failure is None


@pytest.mark.anyio
async def test_inline_persist_fallback_with_payload_encryption_and_workspace_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Encrypted payloads round-trip PendingResultPersistence and stay workspace-scoped."""
    monkeypatch.setattr(config, "TRACECAT__WORKFLOW_RETURN_STRATEGY", "context")
    monkeypatch.setattr(config, "TEMPORAL__PAYLOAD_ENCRYPTION_ENABLED", True)
    monkeypatch.setattr(
        config,
        "TEMPORAL__PAYLOAD_ENCRYPTION_KEYRING",
        orjson.dumps(
            {
                "current_key_id": "v1",
                "keys": {"v1": "inline-persist-e2e-root-key"},
            }
        ).decode(),
    )
    monkeypatch.setattr(config, "TEMPORAL__PAYLOAD_ENCRYPTION_KEYRING_ARN", None)
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", True, raising=False
    )
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_INLINE_PERSIST_FALLBACK_ENABLED", True, raising=False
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
    reset_temporal_payload_codec_cache()
    reset_temporal_payload_secret_cache()

    stored_blobs: dict[str, bytes] = {}
    upload_calls = 0
    big_result: dict[str, str] = {"payload": "e" * 100_000}

    async def _action(*_args: Any, **_kwargs: Any) -> dict[str, str]:
        return big_result

    async def _fail_once_upload(*, content: bytes, key: str, **_kw: Any) -> None:
        nonlocal upload_calls
        upload_calls += 1
        if upload_calls == 1:
            raise HTTPClientError(error="encrypted outage")
        stored_blobs[key] = content

    role_token = ctx_role.set(_role())
    try:
        async with await WorkflowEnvironment.start_local(
            data_converter=get_data_converter(compression_enabled=False),
            search_attributes=[TemporalSearchAttr.ERROR_OWNER.key],
            dev_server_log_level="error",
        ) as encrypted_env:
            with (
                patch.object(
                    blob_module,
                    "ensure_bucket_exists_once",
                    new=AsyncMock(return_value=None),
                ),
                patch.object(blob_module, "upload_file", new=_fail_once_upload),
                patch(
                    "tracecat.executor.activities.get_executor_backend",
                    return_value=object(),
                ),
                patch("tracecat.executor.activities.dispatch_action", new=_action),
            ):
                result, history, _ = await _run_with_workers(
                    encrypted_env,
                    _run_args(max_attempts=1, timeout=30),
                    executor_activities=ExecutorActivities.get_activities(),
                    task_queue=f"inline-persist-encrypted-{uuid.uuid4()}",
                )

        assert isinstance(result, ExternalObject)
        assert orjson.loads(stored_blobs[result.ref.key]) == big_result

        workspace_scope = str(_WORKSPACE_ID).encode("utf-8")
        exec_scheduled_ids = {
            ev.event_id for ev in history.events if schedules_executor_action(ev)
        }
        persist_scheduled_ids = {
            ev.event_id for ev in history.events if schedules_persist_action_result(ev)
        }
        assert exec_scheduled_ids
        assert persist_scheduled_ids

        # Verify inline fallback completion, persist input, and persist completion
        # payloads are all encrypted with workspace scope.
        checked_pending_completion = False
        checked_input = False
        checked_completion = False
        for ev in history.events:
            if (
                ev.event_type is EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED
                and ev.activity_task_completed_event_attributes.scheduled_event_id
                in exec_scheduled_ids
            ):
                for p in ev.activity_task_completed_event_attributes.result.payloads:
                    assert p.metadata.get("encoding") == TRACECAT_TEMPORAL_ENCODING
                    assert p.metadata.get("tracecat_workspace_id") == workspace_scope
                    checked_pending_completion = True
            if ev.event_id in persist_scheduled_ids:
                for p in ev.activity_task_scheduled_event_attributes.input.payloads:
                    assert p.metadata.get("encoding") == TRACECAT_TEMPORAL_ENCODING
                    assert p.metadata.get("tracecat_workspace_id") == workspace_scope
                    checked_input = True
            if (
                ev.event_type is EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED
                and ev.activity_task_completed_event_attributes.scheduled_event_id
                in persist_scheduled_ids
            ):
                for p in ev.activity_task_completed_event_attributes.result.payloads:
                    assert p.metadata.get("encoding") == TRACECAT_TEMPORAL_ENCODING
                    assert p.metadata.get("tracecat_workspace_id") == workspace_scope
                    checked_completion = True
        assert checked_pending_completion
        assert checked_input
        assert checked_completion
    finally:
        ctx_role.reset(role_token)
        reset_temporal_payload_codec_cache()
        reset_temporal_payload_secret_cache()


def _external_identity(obj: ExternalObject) -> tuple[Any, ...]:
    """Compare ExternalObject fields excluding ephemeral default_factory created_at."""
    return (
        obj.type,
        obj.typename,
        obj.ref.backend,
        obj.ref.bucket,
        obj.ref.key,
        obj.ref.size_bytes,
        obj.ref.sha256,
    )


def _mock_service_for_events(
    events: list[HistoryEvent],
) -> WorkflowExecutionsService:
    """Build a WorkflowExecutionsService backed by a captured slice of real Temporal events."""
    client = Mock()
    handle = Mock(spec=WorkflowHandle)

    async def _fetch_events(**_kwargs: Any) -> AsyncGenerator[HistoryEvent, None]:
        for ev in events:
            yield ev

    handle.fetch_history_events.side_effect = lambda **kw: _fetch_events(**kw)
    handle.fetch_history = AsyncMock(return_value=Mock(events=events))
    handle.describe = AsyncMock(
        return_value=Mock(
            raw_description=Mock(pending_activities=[]),
            memo=AsyncMock(return_value={}),
            start_time=None,
        )
    )
    client.get_workflow_handle_for = Mock(return_value=handle)
    service = WorkflowExecutionsService(client=client, role=_role())
    service.require_execution = AsyncMock(return_value=Mock())  # type: ignore[method-assign]
    return service


@pytest.mark.anyio
@pytest.mark.parametrize("mask_output", [False, True])
async def test_execution_service_reads_pending_and_persisted_history_end_to_end(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    mask_output: bool,
) -> None:
    """History/UI/rerun/object readers handle PendingResultPersistence before & after persist."""
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", True, raising=False
    )
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_INLINE_PERSIST_FALLBACK_ENABLED", True, raising=False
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

    stored_blobs: dict[str, bytes] = {}
    upload_calls = 0
    big_result = {"secret_token": "s" * 4_000}

    async def _action(*_args: Any, **_kwargs: Any) -> dict[str, str]:
        return big_result

    async def _fail_once_upload(*, content: bytes, key: str, **_kw: Any) -> None:
        nonlocal upload_calls
        upload_calls += 1
        if upload_calls == 1:
            raise HTTPClientError(error="outage")
        stored_blobs[key] = content

    with (
        patch.object(
            blob_module, "ensure_bucket_exists_once", new=AsyncMock(return_value=None)
        ),
        patch.object(blob_module, "upload_file", new=_fail_once_upload),
        patch(
            "tracecat.executor.activities.get_executor_backend",
            return_value=object(),
        ),
        patch("tracecat.executor.activities.dispatch_action", new=_action),
    ):
        final_result, history, wf_exec_id = await _run_with_workers(
            temporal_env,
            _run_args(max_attempts=1, timeout=30, mask_output=mask_output),
            executor_activities=ExecutorActivities.get_activities(),
            task_queue=f"inline-persist-readers-{mask_output}-{uuid.uuid4()}",
        )

    assert isinstance(final_result, ExternalObject)
    all_events = list(history.events)
    exec_sched = next(ev for ev in all_events if schedules_executor_action(ev))
    persist_sched = next(ev for ev in all_events if schedules_persist_action_result(ev))
    exec_done = next(
        ev
        for ev in all_events
        if ev.event_type is EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED
        and ev.activity_task_completed_event_attributes.scheduled_event_id
        == exec_sched.event_id
    )
    persist_done = next(
        ev
        for ev in all_events
        if ev.event_type is EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED
        and ev.activity_task_completed_event_attributes.scheduled_event_id
        == persist_sched.event_id
    )

    # 1. Mid-outage view: history truncated right after persist_action_result_activity is scheduled.
    mid_events = [ev for ev in all_events if ev.event_id <= persist_sched.event_id]
    mid_service = _mock_service_for_events(mid_events)

    mid_compact = await mid_service.list_workflow_execution_events_compact(wf_exec_id)
    mid_step = next(ev for ev in mid_compact if ev.action_ref == "step_one")
    assert mid_step.status == WorkflowExecutionEventStatus.STARTED
    assert mid_step.close_time is None
    if mask_output:
        assert mid_step.action_result == {"secret_token": REDACTED_ACTION_RESULT}
    else:
        assert mid_step.action_result == big_result
    # persist_action_result_activity never appears as its own action row.
    assert not any(
        ev.action_name == "persist_action_result_activity" for ev in mid_compact
    )

    mid_full = await mid_service.list_workflow_execution_events(wf_exec_id)
    mid_full_done = next(
        ev
        for ev in mid_full
        if ev.event_type == WorkflowEventType.ACTIVITY_TASK_COMPLETED
        and ev.event_group is not None
        and ev.event_group.action_ref == "step_one"
    )
    assert isinstance(mid_full_done.result, dict)
    if mask_output:
        assert mid_full_done.result["data"] == {"secret_token": REDACTED_ACTION_RESULT}
    else:
        assert mid_full_done.result["type"] == "inline"
        assert mid_full_done.result["data"] == big_result

    mid_rerun = await mid_service.get_rerun_source(wf_exec_id)
    assert mid_rerun.actions["step_one"].fixed is None
    assert mid_rerun.actions["step_one"].reason is not None

    if mask_output:
        with pytest.raises(WorkflowExecutionResultMaskedError):
            await mid_service.get_external_action_result(
                wf_exec_id, exec_sched.event_id
            )
    else:
        with pytest.raises(TypeError, match="not external"):
            await mid_service.get_external_action_result(
                wf_exec_id, exec_sched.event_id
            )

    # 2. Completed view: persist_action_result_activity finished with ExternalObject.
    full_service = _mock_service_for_events(all_events)

    compact = await full_service.list_workflow_execution_events_compact(wf_exec_id)
    step = next(ev for ev in compact if ev.action_ref == "step_one")
    assert step.status == WorkflowExecutionEventStatus.COMPLETED
    assert step.close_time is not None
    if mask_output:
        assert isinstance(step.action_result, dict)
        assert step.action_result["type"] == REDACTED_ACTION_RESULT
    else:
        assert isinstance(step.action_result, ExternalObject)
        assert _external_identity(step.action_result) == _external_identity(
            final_result
        )

    full_events = await full_service.list_workflow_execution_events(wf_exec_id)
    full_done = next(
        ev
        for ev in full_events
        if ev.event_type == WorkflowEventType.ACTIVITY_TASK_COMPLETED
        and ev.event_group is not None
        and ev.event_group.action_ref == "step_one"
    )
    assert isinstance(full_done.result, dict)
    if mask_output:
        assert full_done.result["type"] == REDACTED_ACTION_RESULT
    else:
        assert full_done.result["type"] == "external"
        assert full_done.result["ref"]["key"] == final_result.ref.key

    rerun = await full_service.get_rerun_source(wf_exec_id)
    fixed = rerun.actions["step_one"].fixed
    assert fixed is not None
    assert isinstance(fixed.result.result, ExternalObject)
    assert _external_identity(fixed.result.result) == _external_identity(final_result)
    assert fixed.source_event_id == exec_sched.event_id
    assert fixed.mask_output is mask_output
    assert rerun.actions["step_one"].reason is None

    for lookup_id in (exec_sched.event_id, exec_done.event_id, persist_done.event_id):
        if mask_output:
            with pytest.raises(WorkflowExecutionResultMaskedError):
                await full_service.get_external_action_result(wf_exec_id, lookup_id)
        else:
            ext = await full_service.get_external_action_result(wf_exec_id, lookup_id)
            assert _external_identity(ext) == _external_identity(final_result)


@pytest.mark.anyio
async def test_five_parallel_deferred_one_mib_results_serialize_under_grpc_limit(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Five parallel ~1 MiB deferrals serialize persist activities to stay under Temporal's 4 MiB gRPC cap."""
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", True, raising=False
    )
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_INLINE_PERSIST_FALLBACK_ENABLED", True, raising=False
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

    branch_refs = [f"branch_{i}" for i in range(1, 6)]
    # ~980 KiB each: under the 1 MiB inline cap individually, ~4.9 MiB combined (> 4 MiB gRPC cap).
    payload_len = 980_000
    all_branches_ready = asyncio.Event()
    arrived = 0
    dispatched: list[str] = []
    failed_once_keys: set[str] = set()
    stored_blobs: dict[str, bytes] = {}

    async def _parallel_dispatch(*_args: Any, **kwargs: Any) -> dict[str, str]:
        nonlocal arrived
        ref: str = kwargs["input"].task.ref
        dispatched.append(ref)
        if ref == "start":
            return {"ok": "start"}
        arrived += 1
        if arrived == len(branch_refs):
            all_branches_ready.set()
        await asyncio.wait_for(all_branches_ready.wait(), timeout=15)
        return {"branch": ref, "payload": ref[-1] * payload_len}

    async def _fail_first_upload_per_key(
        *,
        content: bytes,
        key: str,
        bucket: str,
        content_type: str | None = None,
        **_kw: Any,
    ) -> None:
        if key not in failed_once_keys:
            failed_once_keys.add(key)
            raise HTTPClientError(error="transient S3 outage during parallel fan-out")
        stored_blobs[key] = content

    wf_id = WorkflowUUID.new(uuid.uuid4())
    run_args = DSLRunArgs(
        wf_id=wf_id,
        role=_role(),
        dsl=DSLInput(
            title="inline-persist-parallel-5mib-test",
            description="Verify 5 parallel ~1 MiB deferred persists serialize under 4 MiB gRPC cap",
            entrypoint=DSLEntrypoint(ref="start"),
            actions=[
                ActionStatement(
                    ref="start",
                    action="core.http_request",
                    args={"url": "https://example.invalid/start"},
                    retry_policy=ActionRetryPolicy(max_attempts=1, timeout=30),
                ),
                *[
                    ActionStatement(
                        ref=ref,
                        action="core.http_request",
                        args={"url": f"https://example.invalid/{ref}"},
                        depends_on=["start"],
                        retry_policy=ActionRetryPolicy(max_attempts=1, timeout=30),
                    )
                    for ref in branch_refs
                ],
            ],
        ),
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "test"},
            actions={"core.http_request": "tracecat_registry"},
        ),
        time_anchor=datetime(2026, 12, 10, tzinfo=UTC),
    )

    wf_exec_id = generate_exec_id(run_args.wf_id)
    task_queue = f"inline-persist-parallel-5mib-{uuid.uuid4()}"
    with (
        patch.object(
            blob_module, "ensure_bucket_exists_once", new=AsyncMock(return_value=None)
        ),
        patch.object(blob_module, "upload_file", new=_fail_first_upload_per_key),
        patch(
            "tracecat.executor.activities.get_executor_backend",
            return_value=object(),
        ),
        patch(
            "tracecat.executor.activities.dispatch_action",
            new=_parallel_dispatch,
        ),
    ):
        with ThreadPoolExecutor(max_workers=8) as executor:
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
                    activities=ExecutorActivities.get_activities(),
                    activity_executor=executor,
                ),
            ):
                handle = await temporal_env.client.start_workflow(
                    DSLWorkflow.run,
                    run_args,
                    id=wf_exec_id,
                    task_queue=task_queue,
                    execution_timeout=timedelta(seconds=60),
                )
                raw_result = await handle.result()
                history = await handle.fetch_history()

    assert isinstance(raw_result, InlineObject)
    assert sorted(dispatched) == sorted(["start", *branch_refs])
    assert len(stored_blobs) == len(branch_refs)

    for ref in branch_refs:
        branch_stored = StoredObjectValidator.validate_python(
            raw_result.data["ACTIONS"][ref]["result"]
        )
        assert isinstance(branch_stored, ExternalObject)
        assert branch_stored.ref.key in stored_blobs
        persisted = orjson.loads(stored_blobs[branch_stored.ref.key])
        assert persisted["branch"] == ref
        assert len(persisted["payload"]) == payload_len

    # Verify persist_action_result_activity executions were strictly serialized:
    # at most one persist activity is in flight at any point in history.
    in_flight_persist: set[int] = set()
    max_concurrent_persist = 0
    persist_scheduled_count = 0
    for ev in history.events:
        if schedules_persist_action_result(ev):
            persist_scheduled_count += 1
            in_flight_persist.add(ev.event_id)
            max_concurrent_persist = max(max_concurrent_persist, len(in_flight_persist))
        elif ev.event_type is EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED:
            in_flight_persist.discard(
                ev.activity_task_completed_event_attributes.scheduled_event_id
            )
    assert persist_scheduled_count == len(branch_refs)
    assert max_concurrent_persist == 1
    assert not in_flight_persist
