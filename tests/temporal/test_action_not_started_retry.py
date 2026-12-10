"""Temporal test-server tests for action NotStarted re-dispatch and attempt accounting."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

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
from tracecat.executor.activities import ExecutorActivities
from tracecat.executor.outcomes import NotStarted
from tracecat.identifiers import OrganizationID
from tracecat.identifiers.workflow import WorkflowUUID, generate_exec_id
from tracecat.registry.lock.types import RegistryLock
from tracecat.storage import object as object_module
from tracecat.storage.object import InlineObject, StoredObject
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


@activity.defn(name=_activity_name(resolve_run_limits_activity))
async def _single_slot_run_limits(_org_id: OrganizationID) -> RunLimitsSnapshot:
    return RunLimitsSnapshot(max_concurrent_actions=1)


@activity.defn(
    name=_activity_name(WorkflowsManagementService.get_error_handler_workflow_id)
)
async def _no_error_handler(
    _input: GetErrorHandlerWorkflowIDActivityInputs,
) -> WorkflowUUID | None:
    return None


@pytest.fixture
async def temporal_env() -> AsyncGenerator[WorkflowEnvironment, None]:
    async with await WorkflowEnvironment.start_local(
        data_converter=get_data_converter(compression_enabled=False),
        search_attributes=[TemporalSearchAttr.ERROR_OWNER.key],
        dev_server_log_level="error",
    ) as environment:
        yield environment


def _single_action_run_args(*, max_attempts: int) -> DSLRunArgs:
    wf_id = WorkflowUUID.new_uuid4()
    action_name = "core.noop"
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
            title="not-started-retry-test",
            description="Synthetic workflow for NotStarted retry tests",
            entrypoint=DSLEntrypoint(ref="step_a"),
            actions=[
                ActionStatement(
                    ref="step_a",
                    action=action_name,
                    args={"value": "hello"},
                    retry_policy=ActionRetryPolicy(
                        max_attempts=max_attempts,
                        timeout=30,
                    ),
                )
            ],
            returns="${{ ACTIONS.step_a.result }}",
        ),
        trigger_inputs=InlineObject(data={"hello": "world"}),
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "test"},
            actions={action_name: "tracecat_registry"},
        ),
        time_anchor=datetime(2026, 1, 1, tzinfo=UTC),
    )


def _parallel_actions_run_args() -> DSLRunArgs:
    wf_id = WorkflowUUID.new_uuid4()
    action_name = "core.noop"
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
            title="not-started-sibling-test",
            description="Synthetic parallel workflow for NotStarted sibling unblocking",
            entrypoint=DSLEntrypoint(),
            actions=[
                ActionStatement(
                    ref="stalled",
                    action=action_name,
                    args={"ref": "stalled"},
                    retry_policy=ActionRetryPolicy(max_attempts=1, timeout=30),
                ),
                ActionStatement(
                    ref="sibling",
                    action=action_name,
                    args={"ref": "sibling"},
                    retry_policy=ActionRetryPolicy(max_attempts=1, timeout=30),
                ),
            ],
            returns={
                "stalled": "${{ ACTIONS.stalled.result }}",
                "sibling": "${{ ACTIONS.sibling.result }}",
            },
        ),
        trigger_inputs=InlineObject(data={}),
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "test"},
            actions={action_name: "tracecat_registry"},
        ),
        time_anchor=datetime(2026, 1, 1, tzinfo=UTC),
    )


@pytest.mark.anyio
async def test_not_started_on_attempt_2_consumes_one_user_attempt(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Action with max_attempts=3 returns NotStarted on attempt 2, then succeeds with remaining=2."""
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False, raising=False
    )
    monkeypatch.setattr(object_module, "_object_storage", None)
    monkeypatch.setattr(workflow_module, "NOT_STARTED_BACKOFF_BASE_SECONDS", 0.05)
    monkeypatch.setattr(workflow_module, "NOT_STARTED_BACKOFF_MAX_SECONDS", 0.1)

    observed: list[tuple[int, int]] = []

    @activity.defn(name="execute_action_activity")
    async def _action_activity(
        input: RunActionInput,
        _role: Role,
    ) -> StoredObject | NotStarted:
        act_attempt = activity.info().attempt
        observed.append((act_attempt, input.not_started_attempts))
        if input.not_started_attempts == 0:
            if act_attempt == 1:
                raise ApplicationError("transient user failure", non_retryable=False)
            # Attempt 2 fails before starting -> return NotStarted(attempt=2).
            return NotStarted(attempt=act_attempt)
        return InlineObject(data={"ok": True})

    task_queue = f"not-started-accounting-{uuid.uuid4()}"
    run_args = _single_action_run_args(max_attempts=3)
    with ThreadPoolExecutor(max_workers=4) as executor:
        async with (
            Worker(
                client=temporal_env.client,
                task_queue=task_queue,
                activities=[
                    _disable_workflow_concurrency_limits,
                    _unlimited_run_limits,
                    resolve_time_anchor_activity,
                    DSLActivities.compile_dsl_dependencies_activity,
                    DSLActivities.normalize_trigger_inputs_activity,
                    DSLActivities.evaluate_single_expression_activity,
                    DSLActivities.evaluate_templated_object_activity,
                    DSLActivities.resolve_return_expression_activity,
                ],
                workflows=[DSLWorkflow],
                workflow_runner=new_sandbox_runner(),
                interceptors=[RuntimeErrorAttributionInterceptor()],
                activity_executor=executor,
            ),
            Worker(
                client=temporal_env.client,
                task_queue=config.TRACECAT__EXECUTOR_QUEUE,
                activities=[_action_activity],
            ),
        ):
            handle = await temporal_env.client.start_workflow(
                DSLWorkflow.run,
                run_args,
                id=generate_exec_id(run_args.wf_id),
                task_queue=task_queue,
                execution_timeout=timedelta(seconds=60),
            )
            result = await handle.result()
            history = await handle.fetch_history()

    assert result == InlineObject(data={"ok": True})
    assert observed == [(1, 0), (2, 0), (1, 1)]

    scheduled_max_attempts = [
        ev.activity_task_scheduled_event_attributes.retry_policy.maximum_attempts
        for ev in history.events
        if ev.HasField("activity_task_scheduled_event_attributes")
        and ev.activity_task_scheduled_event_attributes.activity_type.name
        == "execute_action_activity"
    ]
    # Dispatch 1 started with max_attempts=3; attempt 1 failed, attempt 2 returned
    # NotStarted(2), leaving remaining=2 for dispatch 2.
    assert scheduled_max_attempts == [3, 2]

    replay_result = await Replayer(
        workflows=[DSLWorkflow],
        workflow_runner=new_sandbox_runner(),
        data_converter=temporal_env.client.data_converter,
        interceptors=[RuntimeErrorAttributionInterceptor()],
    ).replay_workflow(history, raise_on_replay_failure=False)
    assert replay_result.replay_failure is None


@pytest.mark.anyio
async def test_not_started_on_attempt_2_enforces_remaining_2_budget(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After attempt 1 fails and attempt 2 returns NotStarted, exactly 2 attempts remain."""
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False, raising=False
    )
    monkeypatch.setattr(object_module, "_object_storage", None)
    monkeypatch.setattr(workflow_module, "NOT_STARTED_BACKOFF_BASE_SECONDS", 0.05)
    monkeypatch.setattr(workflow_module, "NOT_STARTED_BACKOFF_MAX_SECONDS", 0.1)

    user_failures = 0

    @activity.defn(name="execute_action_activity")
    async def _action_activity(
        input: RunActionInput,
        _role: Role,
    ) -> StoredObject | NotStarted:
        nonlocal user_failures
        act_attempt = activity.info().attempt
        if input.not_started_attempts == 0 and act_attempt == 2:
            return NotStarted(attempt=act_attempt)
        user_failures += 1
        raise ApplicationError("user failure", non_retryable=False)

    task_queue = f"not-started-budget-{uuid.uuid4()}"
    run_args = _single_action_run_args(max_attempts=3)
    with ThreadPoolExecutor(max_workers=4) as executor:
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
                    DSLActivities.normalize_trigger_inputs_activity,
                    DSLActivities.evaluate_single_expression_activity,
                    DSLActivities.evaluate_templated_object_activity,
                    DSLActivities.resolve_return_expression_activity,
                ],
                workflows=[DSLWorkflow],
                workflow_runner=new_sandbox_runner(),
                interceptors=[RuntimeErrorAttributionInterceptor()],
                activity_executor=executor,
            ),
            Worker(
                client=temporal_env.client,
                task_queue=config.TRACECAT__EXECUTOR_QUEUE,
                activities=[_action_activity],
            ),
        ):
            handle = await temporal_env.client.start_workflow(
                DSLWorkflow.run,
                run_args,
                id=generate_exec_id(run_args.wf_id),
                task_queue=task_queue,
                execution_timeout=timedelta(seconds=60),
            )
            with pytest.raises(WorkflowFailureError):
                await handle.result()

    # 1 user attempt before NotStarted(2) + 2 remaining attempts on re-dispatch = 3.
    assert user_failures == 3


@pytest.mark.anyio
async def test_sibling_action_runs_while_not_started_backs_off(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With run throttle=1, a sibling completes while another action sleeps in NotStarted backoff."""
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False, raising=False
    )
    monkeypatch.setattr(object_module, "_object_storage", None)
    monkeypatch.setattr(workflow_module, "NOT_STARTED_BACKOFF_BASE_SECONDS", 1.5)
    monkeypatch.setattr(workflow_module, "NOT_STARTED_BACKOFF_MAX_SECONDS", 1.5)

    events: list[str] = []

    @activity.defn(name="execute_action_activity")
    async def _action_activity(
        input: RunActionInput,
        _role: Role,
    ) -> StoredObject | NotStarted:
        ref = input.task.ref
        if ref == "stalled" and input.not_started_attempts == 0:
            events.append("stalled:not_started")
            return NotStarted(attempt=1)
        events.append(f"{ref}:succeeded")
        return InlineObject(data={"ref": ref})

    task_queue = f"not-started-sibling-{uuid.uuid4()}"
    run_args = _parallel_actions_run_args()
    with ThreadPoolExecutor(max_workers=4) as executor:
        async with (
            Worker(
                client=temporal_env.client,
                task_queue=task_queue,
                activities=[
                    _disable_workflow_concurrency_limits,
                    _single_slot_run_limits,
                    resolve_time_anchor_activity,
                    DSLActivities.compile_dsl_dependencies_activity,
                    DSLActivities.normalize_trigger_inputs_activity,
                    DSLActivities.evaluate_single_expression_activity,
                    DSLActivities.evaluate_templated_object_activity,
                    DSLActivities.resolve_return_expression_activity,
                ],
                workflows=[DSLWorkflow],
                workflow_runner=new_sandbox_runner(),
                interceptors=[RuntimeErrorAttributionInterceptor()],
                activity_executor=executor,
            ),
            Worker(
                client=temporal_env.client,
                task_queue=config.TRACECAT__EXECUTOR_QUEUE,
                activities=[_action_activity],
            ),
        ):
            handle = await temporal_env.client.start_workflow(
                DSLWorkflow.run,
                run_args,
                id=generate_exec_id(run_args.wf_id),
                task_queue=task_queue,
                execution_timeout=timedelta(seconds=60),
            )
            result = await handle.result()

    assert result == InlineObject(
        data={"stalled": {"ref": "stalled"}, "sibling": {"ref": "sibling"}}
    )
    # sibling must have completed before stalled finished its backoff and retried.
    assert events.index("sibling:succeeded") < events.index("stalled:succeeded")


@pytest.mark.anyio
async def test_real_executor_activity_recovers_after_backend_init_failure(
    temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real ExecutorActivities.execute_action_activity recovers via NotStarted on max_attempts=1."""
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False, raising=False
    )
    monkeypatch.setattr(object_module, "_object_storage", None)
    monkeypatch.setattr(workflow_module, "NOT_STARTED_BACKOFF_BASE_SECONDS", 0.05)
    monkeypatch.setattr(workflow_module, "NOT_STARTED_BACKOFF_MAX_SECONDS", 0.1)

    backend_calls = 0

    def _flaky_backend() -> object:
        nonlocal backend_calls
        backend_calls += 1
        if backend_calls == 1:
            raise RuntimeError("executor backend temporarily unavailable")
        return object()

    dispatch_mock = AsyncMock(return_value={"status": "recovered"})
    task_queue = f"not-started-real-executor-{uuid.uuid4()}"
    run_args = _single_action_run_args(max_attempts=1)

    with (
        patch(
            "tracecat.executor.activities.get_executor_backend",
            new=_flaky_backend,
        ),
        patch(
            "tracecat.executor.activities.dispatch_action",
            new=dispatch_mock,
        ),
        ThreadPoolExecutor(max_workers=4) as executor,
    ):
        async with (
            Worker(
                client=temporal_env.client,
                task_queue=task_queue,
                activities=[
                    _disable_workflow_concurrency_limits,
                    _unlimited_run_limits,
                    resolve_time_anchor_activity,
                    DSLActivities.compile_dsl_dependencies_activity,
                    DSLActivities.normalize_trigger_inputs_activity,
                    DSLActivities.evaluate_single_expression_activity,
                    DSLActivities.evaluate_templated_object_activity,
                    DSLActivities.resolve_return_expression_activity,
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
                execution_timeout=timedelta(seconds=60),
            )
            result = await handle.result()

    assert result == InlineObject(data={"status": "recovered"})
    assert backend_calls == 2
    assert dispatch_mock.await_count == 1
