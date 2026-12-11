"""Temporal failure-injection, replay, and mixed-version tests for Design X1.

Proves end to end against a real Temporal time-skipping server that:
- Retryable platform failures retry indefinitely via Temporal (``maximum_attempts=0``)
  with zero workflow history growth and zero user retry budget burned.
- Retryable user failures return ``WorkflowUserRetryMarker``, sleep in the workflow
  (``1s, 2s, ...``, cap ``100s``) outside the run throttle, track logical
  ``user_attempt``, and exhaust cleanly at ``max_attempts``.
- ``max_attempts == 0`` (unlimited user retries) delegates retries to Temporal with
  zero workflow history growth.
- Deterministic errors, unclassified platform ``ApplicationError``s, and host-OOM
  guardrails fail fast on attempt 1 even under ``maximum_attempts=0``.
- Mixed retryable ``for_each`` batches charge user retry budget while keeping
  platform attribution.
- ``NotAdmitted`` on Temporal attempt > 1 under X1 retries without consuming user
  budget and sets ``workflow_owned_user_retries=True``.
- Pre-X1 interrupted and exhausted histories replay cleanly, and post-X1 histories
  replay cleanly even if the flag is rolled back.
- Both mixed-version rollout directions (old workflow -> new executor, and Deploy 1
  flag-off workflow -> old executor) remain safe.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from temporalio import activity
from temporalio.api.enums.v1 import EventType, IndexedValueType
from temporalio.api.operatorservice.v1 import AddSearchAttributesRequest
from temporalio.client import Client, WorkflowFailureError, WorkflowHistory
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from tracecat import config
from tracecat.admission.gate import NotAdmittedError
from tracecat.admission.types import ConcurrencyResource, parse_not_admitted
from tracecat.auth.types import Role
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.dsl._converter import get_data_converter
from tracecat.dsl.action import DSLActivities
from tracecat.dsl.common import DSLEntrypoint, DSLInput, DSLRunArgs
from tracecat.dsl.error_transport import (
    ActionErrorTransportDetail,
    parse_classified_action_error_payload,
)
from tracecat.dsl.init_activities import (
    RunLimitsSnapshot,
    resolve_run_limits_activity,
    resolve_workflow_concurrency_limits_enabled_activity,
)
from tracecat.dsl.interceptor import RuntimeErrorAttributionInterceptor
from tracecat.dsl.schemas import ActionRetryPolicy, ActionStatement, RunActionInput
from tracecat.dsl.worker import new_sandbox_runner
from tracecat.dsl.workflow import DSLWorkflow
from tracecat.exceptions import (
    EntitlementRequired,
    ExecutionError,
    LoopExecutionError,
    TracecatExpressionError,
)
from tracecat.executor import activities as executor_activities_module
from tracecat.executor.activities import ExecutorActivities
from tracecat.executor.schemas import ExecutorActionErrorInfo
from tracecat.identifiers import OrganizationID
from tracecat.identifiers.workflow import WorkflowUUID, generate_exec_id
from tracecat.registry.lock.types import RegistryLock
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorClassification,
    RuntimeErrorKind,
    RuntimeErrorOwner,
)
from tracecat.sandbox.exceptions import (
    SandboxInfrastructureError,
    SandboxWorkloadError,
)
from tracecat.sandbox.types import SandboxErrorCode
from tracecat.storage.object import ExternalObject, InlineObject, ObjectRef
from tracecat.temporal.errors import (
    extract_error_classification,
    extract_error_classifications,
)
from tracecat.workflow.executions.enums import TemporalSearchAttr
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


@activity.defn(
    name=_activity_name(WorkflowsManagementService.get_error_handler_workflow_id)
)
async def _no_error_handler(_input: GetErrorHandlerWorkflowIDActivityInputs) -> None:
    return None


def _make_run_limits_activity(
    *,
    workflow_owned_user_retries: bool,
    max_concurrent_actions: int | None = None,
) -> Callable[..., Any]:
    @activity.defn(name=_activity_name(resolve_run_limits_activity))
    async def _resolve_limits(_org_id: OrganizationID) -> RunLimitsSnapshot:
        return RunLimitsSnapshot(
            max_concurrent_actions=max_concurrent_actions,
            workflow_owned_user_retries=workflow_owned_user_retries,
        )

    return _resolve_limits


def _role() -> Role:
    return Role(
        type="service",
        service_id="tracecat-executor",
        user_id=uuid.UUID("33333333-4444-4555-8666-777777777777"),
        workspace_id=_WORKSPACE_ID,
        organization_id=_ORG_ID,
        scopes=SERVICE_PRINCIPAL_SCOPES["tracecat-executor"],
    )


def _run_args(
    *,
    max_attempts: int = 1,
    trigger_inputs: InlineObject[Any] | ExternalObject | None = None,
) -> DSLRunArgs:
    wf_id = WorkflowUUID.new_uuid4()
    action = ActionStatement(
        ref="step_one",
        action="core.http_request",
        args={"url": "https://example.invalid"},
        retry_policy=ActionRetryPolicy(max_attempts=max_attempts, timeout=30),
    )
    return DSLRunArgs(
        wf_id=wf_id,
        role=_role(),
        dsl=DSLInput(
            title="x1-retry-test",
            description="Design X1 retry separation test",
            entrypoint=DSLEntrypoint(ref="step_one"),
            actions=[action],
        ),
        trigger_inputs=trigger_inputs or InlineObject(data={"source": "x1-test"}),
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "test"},
            actions={"core.http_request": "tracecat_registry"},
        ),
        time_anchor=datetime(2026, 1, 1, tzinfo=UTC),
    )


def _error_info(
    message: str, *, loop_iteration: int | None = None
) -> ExecutorActionErrorInfo:
    return ExecutorActionErrorInfo(
        type="RuntimeError",
        message=message,
        action_name="core.http_request",
        filename="<test>",
        function="run",
        loop_iteration=loop_iteration,
    )


def _scheduled_action_events(history: WorkflowHistory) -> list[Any]:
    return [
        event
        for event in history.events
        if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
        and event.activity_task_scheduled_event_attributes.activity_type.name
        == "execute_action_activity"
    ]


def _timer_durations_seconds(history: WorkflowHistory) -> list[float]:
    durations: list[float] = []
    for event in history.events:
        if event.event_type == EventType.EVENT_TYPE_TIMER_STARTED:
            timeout = event.timer_started_event_attributes.start_to_fire_timeout
            durations.append(timeout.seconds + timeout.nanos / 1_000_000_000)
    return durations


@pytest.fixture
async def env() -> AsyncGenerator[WorkflowEnvironment, None]:
    async with await WorkflowEnvironment.start_time_skipping(
        data_converter=get_data_converter(compression_enabled=False),
    ) as environment:
        await environment.client.operator_service.add_search_attributes(
            AddSearchAttributesRequest(
                search_attributes={
                    attr.value: IndexedValueType.INDEXED_VALUE_TYPE_KEYWORD
                    for attr in TemporalSearchAttr
                }
            )
        )
        yield environment


@asynccontextmanager
async def _workers(
    client: Client,
    task_queue: str,
    *,
    workflow_owned_user_retries: bool,
    executor_activity: Callable[..., Any] | None = None,
    max_concurrent_actions: int | None = None,
) -> AsyncGenerator[None, None]:
    with ThreadPoolExecutor(max_workers=4) as pool:
        async with (
            Worker(
                client=client,
                task_queue=task_queue,
                activities=[
                    _disable_workflow_concurrency_limits,
                    _make_run_limits_activity(
                        workflow_owned_user_retries=workflow_owned_user_retries,
                        max_concurrent_actions=max_concurrent_actions,
                    ),
                    DSLActivities.compile_dsl_dependencies_activity,
                    _no_error_handler,
                ],
                workflows=[DSLWorkflow],
                workflow_runner=new_sandbox_runner(),
                interceptors=[RuntimeErrorAttributionInterceptor()],
                activity_executor=pool,
            ),
            Worker(
                client=client,
                task_queue=config.TRACECAT__EXECUTOR_QUEUE,
                activities=[
                    executor_activity or ExecutorActivities.execute_action_activity,
                    ExecutorActivities.persist_action_result_activity,
                ],
                activity_executor=pool,
            ),
        ):
            yield


async def _replay_history(history: WorkflowHistory) -> None:
    replayer = Replayer(
        workflows=[DSLWorkflow],
        workflow_runner=new_sandbox_runner(),
        data_converter=get_data_converter(compression_enabled=False),
        interceptors=[RuntimeErrorAttributionInterceptor()],
    )
    await replayer.replay_workflow(history)


@pytest.mark.anyio
async def test_x1_platform_retries_succeed_after_12_failures_with_zero_history_growth(
    env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Platform retries exceed user max_attempts without burning budget or growing history."""
    monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", set())
    monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL", 0)
    monkeypatch.setattr(config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False)

    seen_attempts: list[tuple[int, int | None]] = []

    async def scripted_dispatch(
        *, backend: object, input: RunActionInput, max_concurrency: int | None = None
    ) -> dict[str, bool]:
        del backend, max_concurrency
        act_attempt = activity.info().attempt
        seen_attempts.append((act_attempt, input.user_attempt))
        if len(seen_attempts) <= 12:
            raise SandboxInfrastructureError("transient sandbox host failure")
        return {"recovered": True}

    task_queue = f"x1-platform-retry-{uuid.uuid4()}"
    run_args = _run_args(max_attempts=1)

    with (
        patch.object(
            executor_activities_module, "get_executor_backend", return_value=object()
        ),
        patch.object(
            executor_activities_module, "dispatch_action", side_effect=scripted_dispatch
        ),
    ):
        async with _workers(env.client, task_queue, workflow_owned_user_retries=True):
            handle = await env.client.start_workflow(
                DSLWorkflow.run,
                run_args,
                id=generate_exec_id(run_args.wf_id),
                task_queue=task_queue,
                execution_timeout=timedelta(minutes=30),
            )
            await handle.result()
            history = await handle.fetch_history()

    assert len(seen_attempts) == 13
    assert [a for a, _ in seen_attempts] == list(range(1, 14))
    assert all(user_attempt == 1 for _, user_attempt in seen_attempts)
    assert len(_scheduled_action_events(history)) == 1
    assert _timer_durations_seconds(history) == []


@pytest.mark.anyio
async def test_x1_retryable_user_error_sleeps_exponentially_and_exhausts_at_max_attempts(
    env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retryable user errors sleep 1s, 2s in workflow and fail with logical user_attempt=3."""
    monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", set())
    monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL", 0)
    monkeypatch.setattr(config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False)

    seen_user_attempts: list[int | None] = []

    async def always_fail_user(
        *, backend: object, input: RunActionInput, max_concurrency: int | None = None
    ) -> dict[str, bool]:
        del backend, max_concurrency
        seen_user_attempts.append(input.user_attempt)
        raise ExecutionError(info=_error_info("Upstream 502 Bad Gateway"))

    task_queue = f"x1-user-retry-{uuid.uuid4()}"
    run_args = _run_args(max_attempts=3)

    with (
        patch.object(
            executor_activities_module, "get_executor_backend", return_value=object()
        ),
        patch.object(
            executor_activities_module, "dispatch_action", side_effect=always_fail_user
        ),
    ):
        async with _workers(env.client, task_queue, workflow_owned_user_retries=True):
            handle = await env.client.start_workflow(
                DSLWorkflow.run,
                run_args,
                id=generate_exec_id(run_args.wf_id),
                task_queue=task_queue,
                execution_timeout=timedelta(minutes=5),
            )
            with pytest.raises(WorkflowFailureError) as exc_info:
                await handle.result()
            history = await handle.fetch_history()

    assert seen_user_attempts == [1, 2, 3]
    assert len(_scheduled_action_events(history)) == 3
    assert _timer_durations_seconds(history) == [1.0, 2.0]

    classifications = extract_error_classifications(exc_info.value)
    assert classifications
    assert classifications[0].owner is RuntimeErrorOwner.USER
    assert classifications[0].kind is RuntimeErrorKind.ACTION_EXECUTION_FAILED
    assert classifications[0].retry_disposition is RetryDisposition.RETRYABLE

    # Verify the last activity failed with logical attempt == 3 in ActionErrorInfo.
    failed_events = [
        e
        for e in history.events
        if e.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_FAILED
    ]
    assert len(failed_events) == 3
    last_details = failed_events[
        -1
    ].activity_task_failed_event_attributes.failure.application_failure_info.details
    decoded = get_data_converter(
        compression_enabled=False
    ).payload_converter.from_payloads(list(last_details.payloads))
    transport = parse_classified_action_error_payload(decoded[0])
    assert isinstance(transport, ActionErrorTransportDetail)
    assert transport.diagnostic is not None
    assert transport.diagnostic.attempt == 3


@pytest.mark.anyio
async def test_x1_platform_retries_do_not_consume_user_retry_budget(
    env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Platform retries inside user_attempt 1 and 2 leave user budget untouched."""
    monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", set())
    monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL", 0)
    monkeypatch.setattr(config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False)

    calls: list[tuple[int | None, int]] = []

    async def scripted_dispatch(
        *, backend: object, input: RunActionInput, max_concurrency: int | None = None
    ) -> dict[str, bool]:
        del backend, max_concurrency
        act_attempt = activity.info().attempt
        calls.append((input.user_attempt, act_attempt))
        if input.user_attempt == 1:
            if act_attempt <= 4:
                raise SandboxInfrastructureError("platform blip on user attempt 1")
            raise ExecutionError(info=_error_info("user transient 503"))
        if act_attempt <= 3:
            raise SandboxInfrastructureError("platform blip on user attempt 2")
        return {"ok": True}

    task_queue = f"x1-mixed-recovery-{uuid.uuid4()}"
    run_args = _run_args(max_attempts=2)

    with (
        patch.object(
            executor_activities_module, "get_executor_backend", return_value=object()
        ),
        patch.object(
            executor_activities_module, "dispatch_action", side_effect=scripted_dispatch
        ),
    ):
        async with _workers(env.client, task_queue, workflow_owned_user_retries=True):
            handle = await env.client.start_workflow(
                DSLWorkflow.run,
                run_args,
                id=generate_exec_id(run_args.wf_id),
                task_queue=task_queue,
                execution_timeout=timedelta(minutes=15),
            )
            await handle.result()
            history = await handle.fetch_history()

    assert calls == [
        (1, 1),
        (1, 2),
        (1, 3),
        (1, 4),
        (1, 5),
        (2, 1),
        (2, 2),
        (2, 3),
        (2, 4),
    ]
    assert len(_scheduled_action_events(history)) == 2
    assert _timer_durations_seconds(history) == [1.0]

    # Post-X1 history must replay cleanly even after toggling the env flag off.
    monkeypatch.setattr(config, "TRACECAT__WORKFLOW_OWNED_USER_RETRIES", False)
    await _replay_history(history)


@pytest.mark.anyio
async def test_x1_unlimited_user_retries_uses_temporal_retry_with_zero_history_growth(
    env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fable's amendment: max_attempts == 0 lets Temporal retry with 0 history growth."""
    monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", set())
    monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL", 0)
    monkeypatch.setattr(config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False)

    attempts = 0

    async def fail_five_times(
        *, backend: object, input: RunActionInput, max_concurrency: int | None = None
    ) -> dict[str, bool]:
        nonlocal attempts
        del backend, input, max_concurrency
        attempts += 1
        if attempts <= 5:
            raise ExecutionError(info=_error_info("retry forever until ready"))
        return {"ready": True}

    task_queue = f"x1-unlimited-{uuid.uuid4()}"
    run_args = _run_args(max_attempts=0)

    with (
        patch.object(
            executor_activities_module, "get_executor_backend", return_value=object()
        ),
        patch.object(
            executor_activities_module, "dispatch_action", side_effect=fail_five_times
        ),
    ):
        async with _workers(env.client, task_queue, workflow_owned_user_retries=True):
            handle = await env.client.start_workflow(
                DSLWorkflow.run,
                run_args,
                id=generate_exec_id(run_args.wf_id),
                task_queue=task_queue,
                execution_timeout=timedelta(minutes=15),
            )
            await handle.result()
            history = await handle.fetch_history()

    assert attempts == 6
    assert len(_scheduled_action_events(history)) == 1
    assert _timer_durations_seconds(history) == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("error_factory", "expected_owner", "expected_kind"),
    [
        pytest.param(
            lambda: EntitlementRequired("entitlement missing"),
            RuntimeErrorOwner.USER,
            RuntimeErrorKind.TENANT_ENTITLEMENT_DENIED,
            id="entitlement-required",
        ),
        pytest.param(
            lambda: SandboxWorkloadError(
                "oom", error_code=SandboxErrorCode.RESOURCE_LIMIT_EXCEEDED
            ),
            RuntimeErrorOwner.USER,
            RuntimeErrorKind.SANDBOX_RESOURCE_LIMIT_EXCEEDED,
            id="sandbox-resource-limit",
        ),
        pytest.param(
            lambda: TracecatExpressionError("invalid expr"),
            RuntimeErrorOwner.USER,
            RuntimeErrorKind.WORKFLOW_EXPRESSION_INVALID,
            id="expression-invalid",
        ),
        pytest.param(
            lambda: ApplicationError("unclassified", type="CustomPlatform"),
            RuntimeErrorOwner.PLATFORM,
            RuntimeErrorKind.RUNTIME_UNCLASSIFIED,
            id="unclassified-platform-application-error",
        ),
    ],
)
async def test_x1_deterministic_and_unclassified_errors_fail_fast_on_attempt_one(
    env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    error_factory: Callable[[], Exception],
    expected_owner: RuntimeErrorOwner,
    expected_kind: RuntimeErrorKind,
) -> None:
    """Deterministic user errors and unclassified platform errors never retry."""
    monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", set())
    monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL", 0)
    monkeypatch.setattr(config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False)

    calls = 0

    async def fail_deterministically(
        *, backend: object, input: RunActionInput, max_concurrency: int | None = None
    ) -> dict[str, bool]:
        nonlocal calls
        del backend, input, max_concurrency
        calls += 1
        raise error_factory()

    task_queue = f"x1-fail-fast-{uuid.uuid4()}"
    run_args = _run_args(max_attempts=3)

    with (
        patch.object(
            executor_activities_module, "get_executor_backend", return_value=object()
        ),
        patch.object(
            executor_activities_module,
            "dispatch_action",
            side_effect=fail_deterministically,
        ),
    ):
        async with _workers(env.client, task_queue, workflow_owned_user_retries=True):
            handle = await env.client.start_workflow(
                DSLWorkflow.run,
                run_args,
                id=generate_exec_id(run_args.wf_id),
                task_queue=task_queue,
                execution_timeout=timedelta(minutes=5),
            )
            with pytest.raises(WorkflowFailureError) as exc_info:
                await handle.result()
            history = await handle.fetch_history()

    assert calls == 1
    assert len(_scheduled_action_events(history)) == 1
    assert _timer_durations_seconds(history) == []
    classifications = extract_error_classifications(exc_info.value)
    assert classifications
    assert classifications[0].owner is expected_owner
    assert classifications[0].kind is expected_kind
    assert classifications[0].retry_disposition is RetryDisposition.NON_RETRYABLE


@pytest.mark.anyio
async def test_x1_mixed_retryable_for_each_charges_user_budget_and_preserves_platform_owner(
    env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mixed platform+user retryable for_each terminates at max_attempts (no infinite loop)."""
    monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", set())
    monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL", 0)
    monkeypatch.setattr(config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False)

    seen_attempts: list[int | None] = []

    async def mixed_loop_failure(
        *, backend: object, input: RunActionInput, max_concurrency: int | None = None
    ) -> dict[str, bool]:
        del backend, max_concurrency
        seen_attempts.append(input.user_attempt)
        platform_err = ExecutionError(
            info=_error_info("sandbox crashed", loop_iteration=0),
            classification=RuntimeErrorClassification.platform(
                kind=RuntimeErrorKind.EXECUTOR_SANDBOX_INFRASTRUCTURE_FAILED,
                message="Tracecat could not run the action sandbox",
                retry_disposition=RetryDisposition.RETRYABLE,
            ),
        )
        user_err = ExecutionError(info=_error_info("upstream 502", loop_iteration=1))
        raise LoopExecutionError([platform_err, user_err])

    task_queue = f"x1-mixed-loop-{uuid.uuid4()}"
    run_args = _run_args(max_attempts=2)

    with (
        patch.object(
            executor_activities_module, "get_executor_backend", return_value=object()
        ),
        patch.object(
            executor_activities_module,
            "dispatch_action",
            side_effect=mixed_loop_failure,
        ),
    ):
        async with _workers(env.client, task_queue, workflow_owned_user_retries=True):
            handle = await env.client.start_workflow(
                DSLWorkflow.run,
                run_args,
                id=generate_exec_id(run_args.wf_id),
                task_queue=task_queue,
                execution_timeout=timedelta(minutes=5),
            )
            with pytest.raises(WorkflowFailureError) as exc_info:
                await handle.result()
            history = await handle.fetch_history()

    assert seen_attempts == [1, 2]
    assert len(_scheduled_action_events(history)) == 2
    classifications = extract_error_classifications(exc_info.value)
    assert classifications
    assert classifications[0].owner is RuntimeErrorOwner.PLATFORM
    assert (
        classifications[0].kind
        is RuntimeErrorKind.EXECUTOR_SANDBOX_INFRASTRUCTURE_FAILED
    )
    assert classifications[0].retry_disposition is RetryDisposition.RETRYABLE


@pytest.mark.anyio
async def test_x1_oom_guardrail_materialized_context_fails_fast_under_uncapped_policy(
    env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Oversized externalized trigger context fails fast on attempt 1 under X1."""
    monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", set())
    monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL", 0)
    monkeypatch.setattr(
        config, "TRACECAT__EXECUTOR_MAX_MATERIALIZED_CONTEXT_BYTES", 512
    )

    oversized_trigger = ExternalObject(
        ref=ObjectRef(
            bucket="test-bucket",
            key="ws/exec/root/trigger.json",
            size_bytes=4096,
            sha256="0" * 64,
        ),
        typename="dict",
    )
    task_queue = f"x1-oom-guard-{uuid.uuid4()}"
    run_args = _run_args(max_attempts=3, trigger_inputs=oversized_trigger)

    async with _workers(env.client, task_queue, workflow_owned_user_retries=True):
        handle = await env.client.start_workflow(
            DSLWorkflow.run,
            run_args,
            id=generate_exec_id(run_args.wf_id),
            task_queue=task_queue,
            execution_timeout=timedelta(minutes=5),
        )
        with pytest.raises(WorkflowFailureError) as exc_info:
            await handle.result()
        history = await handle.fetch_history()

    assert len(_scheduled_action_events(history)) == 1
    assert _timer_durations_seconds(history) == []
    classifications = extract_error_classifications(exc_info.value)
    assert classifications
    assert classifications[0].owner is RuntimeErrorOwner.USER
    assert classifications[0].kind is RuntimeErrorKind.SANDBOX_RESOURCE_LIMIT_EXCEEDED
    assert classifications[0].retry_disposition is RetryDisposition.NON_RETRYABLE


@pytest.mark.anyio
async def test_x1_not_admitted_on_later_platform_attempt_does_not_burn_user_budget(
    env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A NotAdmitted bounce on Temporal attempt 2 retries cleanly without burning budget."""
    monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", set())
    monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL", 0)
    monkeypatch.setattr(config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False)

    acquire_calls = 0
    dispatch_attempts: list[int | None] = []

    async def fake_acquire(**_: Any) -> None:
        nonlocal acquire_calls
        acquire_calls += 1
        # Attempt 1 admitted (then hits platform error); attempt 2 bounced;
        # next activity dispatch admitted and succeeds.
        if acquire_calls == 2:
            raise NotAdmittedError(
                resource=ConcurrencyResource.ACTIONS, in_use=1, limit=1
            )
        return None

    async def scripted_dispatch(
        *, backend: object, input: RunActionInput, max_concurrency: int | None = None
    ) -> dict[str, bool]:
        del backend, max_concurrency
        dispatch_attempts.append(input.user_attempt)
        if len(dispatch_attempts) == 1:
            raise SandboxInfrastructureError("sandbox host rebooted")
        return {"ok": True}

    task_queue = f"x1-not-admitted-{uuid.uuid4()}"
    run_args = _run_args(max_attempts=1)

    with (
        patch.object(
            executor_activities_module.gate, "acquire", side_effect=fake_acquire
        ),
        patch.object(
            executor_activities_module, "get_executor_backend", return_value=object()
        ),
        patch.object(
            executor_activities_module, "dispatch_action", side_effect=scripted_dispatch
        ),
    ):
        async with _workers(
            env.client,
            task_queue,
            workflow_owned_user_retries=True,
            max_concurrent_actions=1,
        ):
            handle = await env.client.start_workflow(
                DSLWorkflow.run,
                run_args,
                id=generate_exec_id(run_args.wf_id),
                task_queue=task_queue,
                execution_timeout=timedelta(minutes=5),
            )
            await handle.result()
            history = await handle.fetch_history()

    assert acquire_calls == 3
    assert dispatch_attempts == [1, 1]
    not_admitted_results = []
    converter = get_data_converter(compression_enabled=False).payload_converter
    for event in history.events:
        if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED:
            payloads = list(
                event.activity_task_completed_event_attributes.result.payloads
            )
            if payloads:
                decoded = converter.from_payloads(payloads)[0]
                if (parsed := parse_not_admitted(decoded)) is not None:
                    not_admitted_results.append(parsed)
    assert len(not_admitted_results) == 1
    assert not_admitted_results[0].attempt == 2
    assert not_admitted_results[0].workflow_owned_user_retries is True
    assert not_admitted_results[0].ran_nothing_for_user is True


@pytest.mark.anyio
async def test_replay_pre_x1_interrupted_and_exhausted_histories(
    env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-X1 interrupted (WorkerShutdown) and exhausted user-failure histories replay cleanly."""
    monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", set())
    monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL", 0)
    monkeypatch.setattr(config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False)

    # 1) Record a pre-X1 interrupted history (max_attempts=1, WorkerShutdown -> retried once).
    shutdown_calls = 0

    @activity.defn(name="execute_action_activity")
    async def _shutdown_once(_input: RunActionInput, _role: Role) -> InlineObject[Any]:
        nonlocal shutdown_calls
        shutdown_calls += 1
        if shutdown_calls == 1:
            raise ApplicationError(
                "Worker is shutting down and this activity did not complete in time",
                type="WorkerShutdown",
            )
        return InlineObject(data={"ok": True})

    tq1 = f"x1-replay-interrupted-{uuid.uuid4()}"
    args1 = _run_args(max_attempts=1)
    async with _workers(
        env.client,
        tq1,
        workflow_owned_user_retries=False,
        executor_activity=_shutdown_once,
    ):
        h1 = await env.client.start_workflow(
            DSLWorkflow.run,
            args1,
            id=generate_exec_id(args1.wf_id),
            task_queue=tq1,
            execution_timeout=timedelta(minutes=5),
        )
        await h1.result()
        interrupted_history = await h1.fetch_history()

    # 2) Record a pre-X1 exhausted user-failure history (max_attempts=3).
    tq2 = f"x1-replay-exhausted-{uuid.uuid4()}"
    args2 = _run_args(max_attempts=3)

    with (
        patch.object(
            executor_activities_module, "get_executor_backend", return_value=object()
        ),
        patch.object(
            executor_activities_module,
            "dispatch_action",
            new=AsyncMock(side_effect=ExecutionError(info=_error_info("user 500"))),
        ),
    ):
        async with _workers(env.client, tq2, workflow_owned_user_retries=False):
            h2 = await env.client.start_workflow(
                DSLWorkflow.run,
                args2,
                id=generate_exec_id(args2.wf_id),
                task_queue=tq2,
                execution_timeout=timedelta(minutes=5),
            )
            with pytest.raises(WorkflowFailureError):
                await h2.result()
            exhausted_history = await h2.fetch_history()

    # Replay both pre-X1 histories with the flag OFF and with the flag ON.
    for flag_value in (False, True):
        monkeypatch.setattr(config, "TRACECAT__WORKFLOW_OWNED_USER_RETRIES", flag_value)
        await _replay_history(interrupted_history)
        await _replay_history(exhausted_history)


@pytest.mark.anyio
async def test_mixed_version_old_workflow_to_new_executor_preserves_user_retries(
    env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direction 1: flag-off/old workflow -> new executor preserves bounded user retries."""
    monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", set())
    monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL", 0)
    monkeypatch.setattr(config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False)

    seen_attempts: list[int] = []

    async def fail_twice_then_succeed(
        *, backend: object, input: RunActionInput, max_concurrency: int | None = None
    ) -> dict[str, bool]:
        del backend, max_concurrency
        assert input.workflow_owned_user_retries is False
        assert input.user_attempt is None
        seen_attempts.append(activity.info().attempt)
        if len(seen_attempts) < 3:
            raise ExecutionError(info=_error_info("transient 502"))
        return {"ok": True}

    task_queue = f"x1-mixed-old-wf-new-exec-{uuid.uuid4()}"
    run_args = _run_args(max_attempts=3)

    with (
        patch.object(
            executor_activities_module, "get_executor_backend", return_value=object()
        ),
        patch.object(
            executor_activities_module,
            "dispatch_action",
            side_effect=fail_twice_then_succeed,
        ),
    ):
        async with _workers(env.client, task_queue, workflow_owned_user_retries=False):
            handle = await env.client.start_workflow(
                DSLWorkflow.run,
                run_args,
                id=generate_exec_id(run_args.wf_id),
                task_queue=task_queue,
                execution_timeout=timedelta(minutes=5),
            )
            await handle.result()
            history = await handle.fetch_history()

    assert seen_attempts == [1, 2, 3]
    scheduled = _scheduled_action_events(history)
    assert len(scheduled) == 1
    assert (
        scheduled[
            0
        ].activity_task_scheduled_event_attributes.retry_policy.maximum_attempts
        == 3
    )


@pytest.mark.anyio
async def test_mixed_version_deploy1_flag_off_workflow_to_old_executor_stays_bounded(
    env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direction 2: Deploy 1 workflow (flag off) -> old executor stays bounded at max_attempts."""
    monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", set())
    monkeypatch.setattr(config, "TRACECAT__WORKFLOW_OWNED_USER_RETRIES", False)

    attempts = 0

    @activity.defn(name="execute_action_activity")
    async def _legacy_executor(input: RunActionInput, _role: Role) -> InlineObject[Any]:
        nonlocal attempts
        assert input.workflow_owned_user_retries is False
        attempts += 1
        raise ApplicationError("legacy retryable user failure", non_retryable=False)

    task_queue = f"x1-mixed-new-wf-old-exec-{uuid.uuid4()}"
    run_args = _run_args(max_attempts=3)

    async with _workers(
        env.client,
        task_queue,
        workflow_owned_user_retries=False,
        executor_activity=_legacy_executor,
    ):
        handle = await env.client.start_workflow(
            DSLWorkflow.run,
            run_args,
            id=generate_exec_id(run_args.wf_id),
            task_queue=task_queue,
            execution_timeout=timedelta(minutes=5),
        )
        with pytest.raises(WorkflowFailureError):
            await handle.result()
        history = await handle.fetch_history()

    assert attempts == 3
    scheduled = _scheduled_action_events(history)
    assert len(scheduled) == 1
    assert (
        scheduled[
            0
        ].activity_task_scheduled_event_attributes.retry_policy.maximum_attempts
        == 3
    )
    assert extract_error_classification(ApplicationError("ok")) is None


@pytest.mark.anyio
async def test_x1_admitted_probe_signals_only_once_across_platform_retries(
    env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Admitted probe signals admission_ack on attempt 1 only, never spamming retries."""
    from unittest.mock import MagicMock

    monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", set())
    monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL", 0)
    monkeypatch.setattr(config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False)

    acquire_calls = 0
    probe_attempts: list[int] = []

    def _fake_lease() -> MagicMock:
        lease = MagicMock()
        lease.units = 1
        lease.renew = AsyncMock(return_value=None)
        lease.release = AsyncMock(return_value=[])
        return lease

    async def fake_acquire(**_: Any) -> MagicMock:
        nonlocal acquire_calls
        acquire_calls += 1
        if acquire_calls == 1:
            raise NotAdmittedError(
                resource=ConcurrencyResource.ACTIONS, in_use=1, limit=1
            )
        return _fake_lease()

    async def scripted_dispatch(
        *, backend: object, input: RunActionInput, max_concurrency: int | None = None
    ) -> dict[str, bool]:
        del backend, max_concurrency
        assert input.ack_admission is True
        act_attempt = activity.info().attempt
        probe_attempts.append(act_attempt)
        if act_attempt < 3:
            raise SandboxInfrastructureError("transient sandbox error on probe")
        return {"ok": True}

    task_queue = f"x1-probe-ack-{uuid.uuid4()}"
    run_args = _run_args(max_attempts=1)

    with (
        patch.object(
            executor_activities_module.gate, "acquire", side_effect=fake_acquire
        ),
        patch.object(
            executor_activities_module, "get_executor_backend", return_value=object()
        ),
        patch.object(
            executor_activities_module, "dispatch_action", side_effect=scripted_dispatch
        ),
    ):
        async with _workers(
            env.client,
            task_queue,
            workflow_owned_user_retries=True,
            max_concurrent_actions=1,
        ):
            handle = await env.client.start_workflow(
                DSLWorkflow.run,
                run_args,
                id=generate_exec_id(run_args.wf_id),
                task_queue=task_queue,
                execution_timeout=timedelta(minutes=5),
            )
            await handle.result()
            history = await handle.fetch_history()

    assert probe_attempts == [1, 2, 3]
    signaled_events = [
        e
        for e in history.events
        if e.event_type == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_SIGNALED
    ]
    assert len(signaled_events) == 1
    assert (
        signaled_events[0].workflow_execution_signaled_event_attributes.signal_name
        == "admission_ack"
    )


@pytest.mark.anyio
async def test_x1_user_retry_backoff_releases_run_throttle_for_sibling(
    env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At max_concurrent_actions=1, a sibling runs while the failing action sleeps."""
    monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", set())
    monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL", 0)
    monkeypatch.setattr(config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False)

    execution_order: list[tuple[str, int | None]] = []

    async def scripted_dispatch(
        *, backend: object, input: RunActionInput, max_concurrency: int | None = None
    ) -> dict[str, Any]:
        del backend, max_concurrency
        execution_order.append((input.task.ref, input.user_attempt))
        if input.task.ref == "retrying" and input.user_attempt == 1:
            raise ExecutionError(info=_error_info("transient user 502"))
        return {"ref": input.task.ref}

    wf_id = WorkflowUUID.new_uuid4()
    run_args = DSLRunArgs(
        wf_id=wf_id,
        role=_role(),
        dsl=DSLInput(
            title="x1-throttle-release",
            description="Verify user backoff releases _run_throttle for sibling",
            entrypoint=DSLEntrypoint(ref="retrying"),
            actions=[
                ActionStatement(
                    ref="retrying",
                    action="core.http_request",
                    args={"url": "https://example.invalid"},
                    retry_policy=ActionRetryPolicy(max_attempts=2, timeout=30),
                ),
                ActionStatement(
                    ref="sibling",
                    action="core.http_request",
                    args={"url": "https://example.invalid"},
                    retry_policy=ActionRetryPolicy(max_attempts=1, timeout=30),
                ),
            ],
        ),
        trigger_inputs=InlineObject(data={"source": "x1-throttle-test"}),
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "test"},
            actions={"core.http_request": "tracecat_registry"},
        ),
        time_anchor=datetime(2026, 1, 1, tzinfo=UTC),
    )

    task_queue = f"x1-throttle-sibling-{uuid.uuid4()}"

    with (
        patch.object(
            executor_activities_module, "get_executor_backend", return_value=object()
        ),
        patch.object(
            executor_activities_module, "dispatch_action", side_effect=scripted_dispatch
        ),
    ):
        async with _workers(
            env.client,
            task_queue,
            workflow_owned_user_retries=True,
            max_concurrent_actions=1,
        ):
            handle = await env.client.start_workflow(
                DSLWorkflow.run,
                run_args,
                id=generate_exec_id(run_args.wf_id),
                task_queue=task_queue,
                execution_timeout=timedelta(minutes=5),
            )
            await handle.result()

    assert execution_order == [
        ("retrying", 1),
        ("sibling", 1),
        ("retrying", 2),
    ]


@pytest.mark.anyio
async def test_x1_deterministic_backend_init_failure_fails_fast_on_attempt_one(
    env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deterministic backend init failure fails fast under uncapped X1 retries."""
    monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", set())
    monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL", 0)

    init_calls = 0

    def broken_backend() -> object:
        nonlocal init_calls
        init_calls += 1
        raise RuntimeError("Executor backend not initialized")

    task_queue = f"x1-backend-init-fail-fast-{uuid.uuid4()}"
    run_args = _run_args(max_attempts=3)

    with patch.object(
        executor_activities_module, "get_executor_backend", side_effect=broken_backend
    ):
        async with _workers(env.client, task_queue, workflow_owned_user_retries=True):
            handle = await env.client.start_workflow(
                DSLWorkflow.run,
                run_args,
                id=generate_exec_id(run_args.wf_id),
                task_queue=task_queue,
                execution_timeout=timedelta(minutes=5),
            )
            with pytest.raises(WorkflowFailureError) as exc_info:
                await handle.result()
            history = await handle.fetch_history()

    assert init_calls == 1
    assert len(_scheduled_action_events(history)) == 1
    assert _timer_durations_seconds(history) == []
    classifications = extract_error_classifications(exc_info.value)
    assert classifications
    assert classifications[0].owner is RuntimeErrorOwner.PLATFORM
    assert (
        classifications[0].kind
        is RuntimeErrorKind.EXECUTOR_BACKEND_INITIALIZATION_FAILED
    )
    assert classifications[0].retry_disposition is RetryDisposition.NON_RETRYABLE


@pytest.mark.anyio
async def test_x1_transient_backend_init_failure_retries_without_burning_user_budget(
    env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Transient backend init connection failure retries via Temporal with 0 history growth."""
    monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", set())
    monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL", 0)
    monkeypatch.setattr(config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False)

    init_calls = 0

    def flaky_backend() -> object:
        nonlocal init_calls
        init_calls += 1
        if init_calls <= 2:
            raise ConnectionError("transient backend socket failure")
        return object()

    task_queue = f"x1-backend-init-transient-{uuid.uuid4()}"
    run_args = _run_args(max_attempts=1)

    with (
        patch.object(
            executor_activities_module,
            "get_executor_backend",
            side_effect=flaky_backend,
        ),
        patch.object(
            executor_activities_module,
            "dispatch_action",
            new=AsyncMock(return_value={"ok": True}),
        ),
    ):
        async with _workers(env.client, task_queue, workflow_owned_user_retries=True):
            handle = await env.client.start_workflow(
                DSLWorkflow.run,
                run_args,
                id=generate_exec_id(run_args.wf_id),
                task_queue=task_queue,
                execution_timeout=timedelta(minutes=5),
            )
            await handle.result()
            history = await handle.fetch_history()

    assert init_calls == 3
    assert len(_scheduled_action_events(history)) == 1
    assert _timer_durations_seconds(history) == []
