"""Unit tests for executor host-OOM poison-pill guardrails."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from temporalio.exceptions import ApplicationError

from tracecat import config
from tracecat.auth.types import Role
from tracecat.dsl.action import materialize_context
from tracecat.dsl.common import create_default_execution_context
from tracecat.dsl.schemas import (
    ActionStatement,
    ExecutionContext,
    RunActionInput,
    RunContext,
    TaskResult,
)
from tracecat.executor import action_runner
from tracecat.executor.secret_preprocessors import SecretEnvProjection
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.registry.lock.types import RegistryLock
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorKind,
    RuntimeErrorOwner,
    TracecatRuntimeError,
)
from tracecat.storage.object import ExternalObject, ObjectRef
from tracecat.temporal.errors import extract_error_classification


@pytest.mark.anyio
async def test_materialize_context_rejects_oversized_external_objects_without_downloading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Oversized externalized inputs fail fast before downloading into host RAM."""
    monkeypatch.setattr(
        config, "TRACECAT__EXECUTOR_MAX_MATERIALIZED_CONTEXT_BYTES", 1024
    )
    large_ref = ObjectRef(
        bucket="test-bucket",
        key="ws/exec/root/a.json",
        size_bytes=2048,
        sha256="0" * 64,
    )
    ctx: ExecutionContext = {
        "ACTIONS": {
            "upstream": TaskResult(
                result=ExternalObject(ref=large_ref, typename="dict"),
                result_typename="dict",
            )
        },
        "TRIGGER": None,
    }
    storage = MagicMock()
    storage.retrieve = AsyncMock()

    with (
        patch("tracecat.dsl.action.get_object_storage", return_value=storage),
        pytest.raises(ApplicationError) as exc_info,
    ):
        await materialize_context(ctx)

    storage.retrieve.assert_not_awaited()
    assert exc_info.value.non_retryable is True
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.kind is RuntimeErrorKind.SANDBOX_RESOURCE_LIMIT_EXCEEDED
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE


@pytest.mark.anyio
async def test_run_action_in_subprocess_rejects_oversized_stdout_before_orjson_loads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Oversized direct-subprocess stdout fails fast before host orjson.loads()."""
    monkeypatch.setattr(config, "TRACECAT__EXECUTOR_MAX_STDOUT_BYTES", 64)

    wf_id = WorkflowUUID.new_uuid4()
    run_input = RunActionInput(
        task=ActionStatement(
            ref="huge_stdout",
            action="core.transform.reshape",
            args={"value": 1},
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
            origins={"tracecat_registry": "v1"},
            actions={"core.transform.reshape": "tracecat_registry"},
        ),
    )

    fake_proc = MagicMock()
    fake_proc.returncode = 0
    oversized_stdout = b'{"success": true, "result": "' + (b"a" * 200) + b'"}'
    role = Role(
        type="service",
        service_id="tracecat-executor",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
    )
    runner = action_runner.ActionRunner.__new__(action_runner.ActionRunner)

    with (
        patch.object(
            action_runner,
            "_direct_subprocess_command",
            return_value=["python3", "-c", "pass"],
        ),
        patch.object(
            action_runner.asyncio,
            "create_subprocess_exec",
            new=AsyncMock(return_value=fake_proc),
        ),
        patch.object(
            action_runner,
            "communicate_process_group",
            new=AsyncMock(return_value=(oversized_stdout, b"")),
        ),
        patch.object(action_runner.orjson, "loads") as mock_orjson_loads,
        pytest.raises(TracecatRuntimeError) as exc_info,
    ):
        await runner._execute_direct(
            input=run_input,
            role=role,
            registry_paths=[],
            secret_projection=SecretEnvProjection(env={}, mask_values=set()),
            timeout=30.0,
            resolved_context=None,
        )

    mock_orjson_loads.assert_not_called()
    classification = exc_info.value.classification
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.kind is RuntimeErrorKind.SANDBOX_RESOURCE_LIMIT_EXCEEDED
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
