from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

import pytest
from temporalio.common import RetryPolicy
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
from tracecat.dsl.common import create_default_execution_context
from tracecat.dsl.schemas import (
    ROOT_STREAM,
    ActionRetryPolicy,
    ActionStatement,
    RunActionInput,
    RunContext,
)
from tracecat.dsl.workflow import DSLWorkflow
from tracecat.dsl.workflow_logging import get_workflow_logger
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.registry.lock.types import RegistryLock
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorClassification,
    RuntimeErrorKind,
)
from tracecat.storage.object import InlineObject
from tracecat.temporal.errors import (
    application_error_from_classification,
    build_workflow_user_retry_marker,
    extract_error_classification,
)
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
        result = await dsl_workflow._execute_action_activity(
            _task(), cast(RunActionInput, object())
        )

    assert result == InlineObject(data={"ok": True})
    assert execute_activity.await_count == 2
    cast(Any, dsl_workflow.logger.warning).assert_called_once_with(
        "Retrying action after executor interruption",
        task_ref="test_action",
        cause_type="TimeoutError",
    )


@pytest.mark.anyio
@pytest.mark.parametrize("max_attempts", [1, 2], ids=["dsl-retry", "temporal-retry"])
async def test_final_heartbeat_timeout_is_classified(max_attempts: int) -> None:
    dsl_workflow = _workflow()
    execute_activity = AsyncMock(
        side_effect=[
            _timeout_error(TimeoutType.HEARTBEAT),
            _timeout_error(TimeoutType.HEARTBEAT),
        ]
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
    assert classification.kind is RuntimeErrorKind.EXECUTOR_ACTIVITY_TIMED_OUT
    assert classification.retry_disposition is RetryDisposition.RETRYABLE
    assert raised.value.non_retryable is False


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
        pytest.raises(ActivityError) as raised,
    ):
        await dsl_workflow._execute_action_activity(
            _task(), cast(RunActionInput, object())
        )

    assert raised.value is failure
    assert execute_activity.await_count == 1


@pytest.mark.anyio
async def test_action_with_configured_retries_has_no_extra_heartbeat_retry() -> None:
    dsl_workflow = _workflow()
    heartbeat_timeout = _timeout_error(TimeoutType.HEARTBEAT)
    execute_activity = AsyncMock(side_effect=heartbeat_timeout)

    with (
        patch("tracecat.dsl.workflow.workflow.execute_activity", new=execute_activity),
        patch("tracecat.dsl.workflow.workflow.patched", return_value=False),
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
    patched.assert_called_once_with(WorkflowPatch.ACTION_WORKER_SHUTDOWN_RETRY)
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


def _real_action_input(
    *, max_attempts: int = 3
) -> tuple[ActionStatement, RunActionInput]:
    wf_id = WorkflowUUID.new_uuid4()
    task = _task(max_attempts=max_attempts)
    arg = RunActionInput(
        task=task,
        exec_context=create_default_execution_context(),
        run_context=RunContext(
            wf_id=wf_id,
            wf_exec_id=f"{wf_id.short()}/exec_x1",
            wf_run_id=uuid.uuid4(),
            environment="test",
            logical_time=datetime(2026, 1, 1, tzinfo=UTC),
        ),
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "test"},
            actions={task.action: "tracecat_registry"},
        ),
    )
    return task, arg


def _marked_user_retry_error(
    *, retry_delay_seconds: float | None = None
) -> ActivityError:
    classification = RuntimeErrorClassification.user(
        kind=RuntimeErrorKind.ACTION_EXECUTION_FAILED,
        message="Upstream 502",
        retry_disposition=RetryDisposition.RETRYABLE,
    )
    app_err = application_error_from_classification(
        classification,
        build_workflow_user_retry_marker(retry_delay_seconds=retry_delay_seconds),
        transport_non_retryable=True,
    )
    return _activity_error_from(app_err)


def _x1_workflow(*, throttle_limit: int | None = None) -> DSLWorkflow:
    wf = _workflow()
    wf._workflow_owned_user_retries = True
    if throttle_limit is not None:
        wf._run_throttle = asyncio.Semaphore(throttle_limit)
    return wf


@pytest.mark.anyio
async def test_x1_user_retry_loop_tracks_logical_attempts_and_exponential_backoff() -> (
    None
):
    dsl_workflow = _x1_workflow()
    task, arg = _real_action_input(max_attempts=3)
    observed_inputs: list[RunActionInput] = []
    observed_policies: list[RetryPolicy] = []
    sleeps: list[timedelta] = []

    outcomes: list[Any] = [
        _marked_user_retry_error(),
        _marked_user_retry_error(retry_delay_seconds=7.5),
        InlineObject(data={"ok": True}),
    ]

    async def fake_execute_activity(
        _name: str, *, args: tuple[Any, ...], retry_policy: RetryPolicy, **_: Any
    ) -> Any:
        observed_inputs.append(args[0])
        observed_policies.append(retry_policy)
        outcome = outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    async def fake_sleep(delay: timedelta) -> None:
        sleeps.append(delay)

    with (
        patch(
            "tracecat.dsl.workflow.workflow.execute_activity", new=fake_execute_activity
        ),
        patch("tracecat.dsl.workflow.workflow.sleep", new=fake_sleep),
    ):
        result = await dsl_workflow._execute_action_activity(task, arg)

    assert result == InlineObject(data={"ok": True})
    assert [inp.user_attempt for inp in observed_inputs] == [1, 2, 3]
    assert all(inp.workflow_owned_user_retries for inp in observed_inputs)
    assert all(
        policy.maximum_attempts == 0
        and policy.initial_interval == timedelta(seconds=2)
        and policy.maximum_interval == timedelta(seconds=300)
        for policy in observed_policies
    )
    assert sleeps == [timedelta(seconds=1), timedelta(seconds=7.5)]


@pytest.mark.anyio
async def test_x1_user_retry_backoff_caps_at_100_seconds() -> None:
    dsl_workflow = _x1_workflow()
    task, arg = _real_action_input(max_attempts=9)
    sleeps: list[timedelta] = []

    async def fake_execute_activity(*_: Any, **__: Any) -> Any:
        raise _marked_user_retry_error()

    async def fake_sleep(delay: timedelta) -> None:
        sleeps.append(delay)

    with (
        patch(
            "tracecat.dsl.workflow.workflow.execute_activity", new=fake_execute_activity
        ),
        patch("tracecat.dsl.workflow.workflow.sleep", new=fake_sleep),
        pytest.raises(ActivityError),
    ):
        await dsl_workflow._execute_action_activity(task, arg)

    assert sleeps == [
        timedelta(seconds=1),
        timedelta(seconds=2),
        timedelta(seconds=4),
        timedelta(seconds=8),
        timedelta(seconds=16),
        timedelta(seconds=32),
        timedelta(seconds=64),
        timedelta(seconds=100),
    ]


@pytest.mark.anyio
async def test_x1_user_retry_releases_run_throttle_during_backoff() -> None:
    dsl_workflow = _x1_workflow(throttle_limit=1)
    task, arg = _real_action_input(max_attempts=2)
    events: list[str] = []
    retry_sleeping = asyncio.Event()
    allow_resume = asyncio.Event()
    calls = 0

    async def fake_execute_activity(
        _name: str, *, args: tuple[Any, ...], **_: Any
    ) -> Any:
        nonlocal calls
        ref = args[0].task.ref
        if ref == "retrying":
            calls += 1
            events.append(f"retrying:{calls}")
            if calls == 1:
                raise _marked_user_retry_error()
            return InlineObject(data={"ok": True})
        events.append("sibling:ran")
        allow_resume.set()
        return InlineObject(data={"sibling": True})

    async def fake_sleep(_delay: timedelta) -> None:
        events.append("retrying:sleep_start")
        retry_sleeping.set()
        await allow_resume.wait()
        events.append("retrying:sleep_end")

    retrying_task = task.model_copy(update={"ref": "retrying"})
    retrying_arg = arg.model_copy(update={"task": retrying_task})
    sibling_task = task.model_copy(
        update={"ref": "sibling", "retry_policy": ActionRetryPolicy(max_attempts=1)}
    )
    sibling_arg = arg.model_copy(update={"task": sibling_task})

    async def run_sibling() -> Any:
        await retry_sleeping.wait()
        return await dsl_workflow._execute_action_activity(sibling_task, sibling_arg)

    with (
        patch(
            "tracecat.dsl.workflow.workflow.execute_activity", new=fake_execute_activity
        ),
        patch("tracecat.dsl.workflow.workflow.sleep", new=fake_sleep),
    ):
        await asyncio.gather(
            dsl_workflow._execute_action_activity(retrying_task, retrying_arg),
            run_sibling(),
        )

    assert events == [
        "retrying:1",
        "retrying:sleep_start",
        "sibling:ran",
        "retrying:sleep_end",
        "retrying:2",
    ]


@pytest.mark.anyio
async def test_x1_unlimited_user_retries_dispatches_once_with_uncapped_policy() -> None:
    dsl_workflow = _x1_workflow()
    task, arg = _real_action_input(max_attempts=0)
    execute_activity = AsyncMock(return_value=InlineObject(data={"ok": True}))
    sleep_mock = AsyncMock()

    with (
        patch("tracecat.dsl.workflow.workflow.execute_activity", new=execute_activity),
        patch("tracecat.dsl.workflow.workflow.sleep", new=sleep_mock),
    ):
        result = await dsl_workflow._execute_action_activity(task, arg)

    assert result == InlineObject(data={"ok": True})
    assert execute_activity.await_count == 1
    sleep_mock.assert_not_awaited()
    assert execute_activity.await_args is not None
    call_kwargs = execute_activity.await_args.kwargs
    assert call_kwargs["retry_policy"].maximum_attempts == 0
    assert call_kwargs["args"][0].workflow_owned_user_retries is True
    assert call_kwargs["args"][0].user_attempt == 1


@pytest.mark.anyio
async def test_x1_deterministic_error_without_marker_fails_fast_on_attempt_one() -> (
    None
):
    dsl_workflow = _x1_workflow()
    task, arg = _real_action_input(max_attempts=3)
    deterministic = _activity_error_from(
        application_error_from_classification(
            RuntimeErrorClassification.user(
                kind=RuntimeErrorKind.TENANT_ENTITLEMENT_DENIED,
                message="Entitlement denied",
                retry_disposition=RetryDisposition.NON_RETRYABLE,
            )
        )
    )
    execute_activity = AsyncMock(side_effect=deterministic)
    sleep_mock = AsyncMock()

    with (
        patch("tracecat.dsl.workflow.workflow.execute_activity", new=execute_activity),
        patch("tracecat.dsl.workflow.workflow.sleep", new=sleep_mock),
        pytest.raises(ActivityError) as raised,
    ):
        await dsl_workflow._execute_action_activity(task, arg)

    assert raised.value is deterministic
    assert execute_activity.await_count == 1
    sleep_mock.assert_not_awaited()


@pytest.mark.anyio
async def test_x1_user_retry_backoff_does_not_overflow_past_attempt_1024() -> None:
    """High max_attempts (> 1024) must not raise OverflowError converting 2**n to float."""
    dsl_workflow = _x1_workflow()
    task, arg = _real_action_input(max_attempts=1026)
    sleeps: list[timedelta] = []

    async def fake_execute_activity(*_: Any, **__: Any) -> Any:
        raise _marked_user_retry_error()

    async def fake_sleep(delay: timedelta) -> None:
        sleeps.append(delay)

    with (
        patch(
            "tracecat.dsl.workflow.workflow.execute_activity",
            new=fake_execute_activity,
        ),
        patch("tracecat.dsl.workflow.workflow.sleep", new=fake_sleep),
        pytest.raises(ActivityError),
    ):
        await dsl_workflow._execute_action_activity(task, arg)

    assert len(sleeps) == 1025
    assert sleeps[0] == timedelta(seconds=1)
    assert sleeps[7] == timedelta(seconds=100)
    assert sleeps[-1] == timedelta(seconds=100)
