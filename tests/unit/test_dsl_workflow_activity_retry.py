from __future__ import annotations

from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

import pytest
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    TimeoutType,
)
from temporalio.exceptions import (
    TimeoutError as TemporalTimeoutError,
)

from tracecat.admission.types import ConcurrencyResource
from tracecat.admission.waiting import RunAdmission
from tracecat.dsl.schemas import (
    ROOT_STREAM,
    ActionRetryPolicy,
    ActionStatement,
    RunActionInput,
)
from tracecat.dsl.workflow import DSLWorkflow
from tracecat.dsl.workflow_logging import get_workflow_logger
from tracecat.runtime.errors import RetryDisposition, RuntimeErrorKind
from tracecat.storage.object import InlineObject
from tracecat.temporal.errors import extract_error_classification
from tracecat.temporal.patches import WorkflowPatch


def _activity_error_from(cause: Exception) -> ActivityError:
    try:
        raise ActivityError(
            "Activity failed",
            scheduled_event_id=1,
            started_event_id=2,
            identity="test-executor",
            activity_type="execute_action_activity",
            activity_id="execute_action_activity",
            retry_state=None,
        ) from cause
    except ActivityError as exc:
        return exc


def _timeout_error(timeout_type: TimeoutType) -> ActivityError:
    return _activity_error_from(
        TemporalTimeoutError(
            "Activity timed out",
            type=timeout_type,
            last_heartbeat_details=[],
        )
    )


def _worker_shutdown_error() -> ActivityError:
    return _activity_error_from(
        ApplicationError(
            "Worker is shutting down and this activity did not complete in time",
            type="WorkerShutdown",
        )
    )


def _action_input() -> RunActionInput:
    return cast(RunActionInput, Mock(stream_id=ROOT_STREAM))


def _workflow() -> DSLWorkflow:
    dsl_workflow = object.__new__(DSLWorkflow)
    dsl_workflow.role = cast(Any, object())
    dsl_workflow.logger = Mock()
    dsl_workflow._action_admission = RunAdmission(
        resource=ConcurrencyResource.ACTIONS, logger=get_workflow_logger()
    )
    return dsl_workflow


def _task(*, max_attempts: int = 1) -> ActionStatement:
    return ActionStatement(
        ref="test_action",
        action="core.transform.reshape",
        retry_policy=ActionRetryPolicy(max_attempts=max_attempts),
    )


@pytest.mark.anyio
async def test_action_retries_once_after_heartbeat_timeout() -> None:
    dsl_workflow = _workflow()
    execute_activity = AsyncMock(
        side_effect=[
            _timeout_error(TimeoutType.HEARTBEAT),
            InlineObject(data={"ok": True}),
        ]
    )

    with (
        patch("tracecat.dsl.workflow.workflow.execute_activity", new=execute_activity),
        patch("tracecat.dsl.workflow.workflow.patched", return_value=True),
    ):
        result = await dsl_workflow._execute_action_activity(_task(), _action_input())

    assert result == InlineObject(data={"ok": True})
    assert execute_activity.await_count == 2
    cast(Any, dsl_workflow.logger.warning).assert_called_once_with(
        "Retrying action after executor interruption",
        task_ref="test_action",
        cause_type="TimeoutError",
    )


@pytest.mark.anyio
async def test_action_propagates_second_heartbeat_timeout() -> None:
    dsl_workflow = _workflow()
    second_timeout = _timeout_error(TimeoutType.HEARTBEAT)
    execute_activity = AsyncMock(
        side_effect=[_timeout_error(TimeoutType.HEARTBEAT), second_timeout]
    )

    with (
        patch("tracecat.dsl.workflow.workflow.execute_activity", new=execute_activity),
        patch("tracecat.dsl.workflow.workflow.patched", return_value=True),
        pytest.raises(ActivityError) as raised,
    ):
        await dsl_workflow._execute_action_activity(_task(), _action_input())

    assert raised.value is second_timeout
    assert execute_activity.await_count == 2


@pytest.mark.anyio
@pytest.mark.parametrize(
    "failure",
    [
        _timeout_error(TimeoutType.START_TO_CLOSE),
        _activity_error_from(ApplicationError("Action failed")),
        _activity_error_from(ApplicationError("Action failed", type="Other")),
    ],
    ids=["start-to-close-timeout", "application-error", "other-error-type"],
)
async def test_action_does_not_retry_other_failures(failure: ActivityError) -> None:
    dsl_workflow = _workflow()
    execute_activity = AsyncMock(side_effect=failure)

    with (
        patch("tracecat.dsl.workflow.workflow.execute_activity", new=execute_activity),
        patch("tracecat.dsl.workflow.workflow.patched", return_value=True),
        pytest.raises(ActivityError) as raised,
    ):
        await dsl_workflow._execute_action_activity(_task(), _action_input())

    assert raised.value is failure
    assert execute_activity.await_count == 1


@pytest.mark.anyio
async def test_action_with_configured_retries_has_no_extra_heartbeat_retry() -> None:
    dsl_workflow = _workflow()
    heartbeat_timeout = _timeout_error(TimeoutType.HEARTBEAT)
    execute_activity = AsyncMock(side_effect=heartbeat_timeout)

    with (
        patch("tracecat.dsl.workflow.workflow.execute_activity", new=execute_activity),
        patch("tracecat.dsl.workflow.workflow.patched", return_value=True),
        pytest.raises(ActivityError) as raised,
    ):
        await dsl_workflow._execute_action_activity(
            _task(max_attempts=2), _action_input()
        )

    assert raised.value is heartbeat_timeout
    assert execute_activity.await_count == 1


@pytest.mark.anyio
async def test_action_preserves_legacy_path_without_retry_patch_marker() -> None:
    dsl_workflow = _workflow()
    heartbeat_timeout = _timeout_error(TimeoutType.HEARTBEAT)
    execute_activity = AsyncMock(side_effect=heartbeat_timeout)

    with (
        patch("tracecat.dsl.workflow.workflow.execute_activity", new=execute_activity),
        patch("tracecat.dsl.workflow.workflow.patched", return_value=False),
        pytest.raises(ActivityError) as raised,
    ):
        await dsl_workflow._execute_action_activity(
            _task(), cast(RunActionInput, object())
        )

    assert raised.value is heartbeat_timeout
    assert execute_activity.await_count == 1


@pytest.mark.anyio
async def test_action_retries_once_after_worker_shutdown() -> None:
    dsl_workflow = _workflow()
    execute_activity = AsyncMock(
        side_effect=[_worker_shutdown_error(), InlineObject(data={"ok": True})]
    )
    patched = Mock(return_value=True)

    with (
        patch("tracecat.dsl.workflow.workflow.execute_activity", new=execute_activity),
        patch("tracecat.dsl.workflow.workflow.patched", new=patched),
    ):
        result = await dsl_workflow._execute_action_activity(_task(), _action_input())

    assert result == InlineObject(data={"ok": True})
    assert execute_activity.await_count == 2
    assert [call.args[0] for call in patched.call_args_list].count(
        WorkflowPatch.ACTION_WORKER_SHUTDOWN_RETRY
    ) == 1
    cast(Any, dsl_workflow.logger.warning).assert_called_once_with(
        "Retrying action after executor interruption",
        task_ref="test_action",
        cause_type="ApplicationError",
    )


@pytest.mark.anyio
@pytest.mark.parametrize("max_attempts", [1, 3], ids=["dsl-retry", "temporal-retry"])
async def test_final_worker_shutdown_is_classified(max_attempts: int) -> None:
    dsl_workflow = _workflow()
    execute_activity = AsyncMock(
        side_effect=[_worker_shutdown_error(), _worker_shutdown_error()]
    )

    with (
        patch("tracecat.dsl.workflow.workflow.execute_activity", new=execute_activity),
        patch("tracecat.dsl.workflow.workflow.patched", return_value=True),
        pytest.raises(ApplicationError) as raised,
    ):
        await dsl_workflow._execute_action_activity(
            _task(max_attempts=max_attempts), _action_input()
        )

    # max_attempts > 1 leaves retries to Temporal: no extra DSL dispatch.
    assert execute_activity.await_count == (2 if max_attempts == 1 else 1)
    classification = extract_error_classification(raised.value)
    assert classification is not None
    assert classification.kind is RuntimeErrorKind.EXECUTOR_WORKER_SHUTDOWN
    assert classification.retry_disposition is RetryDisposition.RETRYABLE
    assert raised.value.non_retryable is False


@pytest.mark.anyio
async def test_worker_shutdown_without_patch_marker_keeps_legacy_failure() -> None:
    dsl_workflow = _workflow()
    worker_shutdown = _worker_shutdown_error()
    execute_activity = AsyncMock(side_effect=worker_shutdown)

    with (
        patch("tracecat.dsl.workflow.workflow.execute_activity", new=execute_activity),
        patch("tracecat.dsl.workflow.workflow.patched", return_value=False),
        pytest.raises(ActivityError) as raised,
    ):
        await dsl_workflow._execute_action_activity(_task(), _action_input())

    assert raised.value is worker_shutdown
    assert execute_activity.await_count == 1


def test_not_started_backoff_honors_configured_cap_below_base(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "tracecat.dsl.workflow.config.TRACECAT__ACTION_NOT_STARTED_INITIAL_BACKOFF_SECONDS",
        5.0,
    )
    monkeypatch.setattr(
        "tracecat.dsl.workflow.config.TRACECAT__ACTION_NOT_STARTED_MAX_BACKOFF_SECONDS",
        2.0,
    )
    fake_rng = Mock()
    fake_rng.uniform.return_value = 1.0
    with patch("tracecat.dsl.workflow.workflow.random", return_value=fake_rng):
        delay = DSLWorkflow._not_started_backoff(4)

    assert delay.total_seconds() == 5.0


def test_not_started_backoff_falls_back_on_non_finite_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "tracecat.dsl.workflow.config.TRACECAT__ACTION_NOT_STARTED_INITIAL_BACKOFF_SECONDS",
        float("nan"),
    )
    monkeypatch.setattr(
        "tracecat.dsl.workflow.config.TRACECAT__ACTION_NOT_STARTED_MAX_BACKOFF_SECONDS",
        float("inf"),
    )
    fake_rng = Mock()
    fake_rng.uniform.return_value = 1.0
    with patch("tracecat.dsl.workflow.workflow.random", return_value=fake_rng):
        first = DSLWorkflow._not_started_backoff(0)
        capped = DSLWorkflow._not_started_backoff(10)

    assert first.total_seconds() == 2.0
    assert capped.total_seconds() == 300.0
