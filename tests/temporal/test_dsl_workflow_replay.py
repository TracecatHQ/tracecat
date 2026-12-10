"""Replay compatibility tests for DSLWorkflow histories."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any, Never

import pytest
from botocore.exceptions import HTTPClientError
from temporalio import activity, workflow
from temporalio.api.enums.v1 import EventType
from temporalio.client import Client, WorkflowFailureError, WorkflowHandle
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from tests.shared import recorded_patch_ids
from tracecat import config
from tracecat.auth.types import Role
from tracecat.dsl import action as action_module
from tracecat.dsl import workflow as workflow_module
from tracecat.dsl._converter import get_data_converter
from tracecat.dsl.action import (
    DSLActivities,
    PrepareSubflowActivityInput,
)
from tracecat.dsl.common import RETRY_POLICIES, DSLEntrypoint, DSLInput, DSLRunArgs
from tracecat.dsl.init_activities import (
    RunLimitsSnapshot,
    resolve_run_limits_activity,
    resolve_workflow_concurrency_limits_enabled_activity,
)
from tracecat.dsl.interceptor import RuntimeErrorAttributionInterceptor
from tracecat.dsl.schemas import (
    ActionRetryPolicy,
    ActionStatement,
    GatherArgs,
    RunActionInput,
    ScatterArgs,
)
from tracecat.dsl.types import ActionErrorInfo, TaskExceptionInfo
from tracecat.dsl.worker import new_sandbox_runner
from tracecat.dsl.workflow import DSLWorkflow
from tracecat.executor.outcomes import NotStarted
from tracecat.expressions.expectations import ExpectedField
from tracecat.identifiers import OrganizationID
from tracecat.identifiers.workflow import WorkflowUUID, generate_exec_id
from tracecat.registry.lock.types import RegistryLock
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorClassification,
    RuntimeErrorKind,
    RuntimeErrorOwner,
)
from tracecat.storage import object as object_module
from tracecat.storage.object import InlineObject, StoredObject
from tracecat.temporal.errors import (
    build_error_transport_detail,
    extract_error_classification,
    raise_application_error_from_classification,
)
from tracecat.temporal.patches import WorkflowPatch
from tracecat.workflow.executions.enums import TemporalSearchAttr
from tracecat.workflow.management.management import WorkflowsManagementService
from tracecat.workflow.management.schemas import GetErrorHandlerWorkflowIDActivityInputs

pytestmark = [pytest.mark.temporal, pytest.mark.integration]


def _activity_name(activity_def: object) -> str:
    """Read the name Temporal attaches dynamically to an activity definition."""
    return getattr(activity_def, "__temporal_activity_definition").name


@activity.defn(
    name=_activity_name(resolve_workflow_concurrency_limits_enabled_activity)
)
async def _disable_workflow_concurrency_limits() -> bool:
    """Keep the replay history focused on the terminal failure boundary."""
    return False


@activity.defn(name=_activity_name(resolve_run_limits_activity))
async def _unlimited_run_limits(_org_id: OrganizationID) -> RunLimitsSnapshot:
    """No per-run budget, as with the concurrency-limits flag off."""
    return RunLimitsSnapshot()


@activity.defn(name=_activity_name(DSLActivities.prepare_subflow_activity))
async def _legacy_prepare_subflow_activity(
    _input: PrepareSubflowActivityInput,
) -> None:
    """Reproduce the unclassified activity failure emitted before ENG-1407."""
    raise RuntimeError("synthetic legacy subflow preparation failure")


def _raise_legacy_workflow_application_error(
    task_exceptions: Mapping[str, TaskExceptionInfo],
) -> Never:
    """Reproduce the terminal ApplicationError emitted before ENG-1407."""
    n_exceptions = len(task_exceptions)
    formatted_exceptions = "\n".join(
        f"{'=' * 10} ({i + 1}/{n_exceptions}) {details.expr_context}.{ref} {'=' * 10}\n\n{info.exception!s}"
        for i, (ref, info) in enumerate(task_exceptions.items())
        if (details := info.details)
    )
    raise ApplicationError(
        f"Workflow failed with {n_exceptions} error(s)\n\n{formatted_exceptions}",
        {ref: info.details for ref, info in task_exceptions.items()},
        non_retryable=True,
        type=ApplicationError.__name__,
    ) from None


def _ignore_terminal_error_owner(_error: ApplicationError) -> None:
    """Reproduce the absence of terminal owner attribution before ENG-1407."""


@pytest.fixture
async def replay_env() -> AsyncGenerator[WorkflowEnvironment, None]:
    """Run replay capture against an isolated real Temporal server."""
    async with await WorkflowEnvironment.start_local(
        data_converter=get_data_converter(compression_enabled=False),
        search_attributes=[TemporalSearchAttr.ERROR_OWNER.key],
        dev_server_log_level="error",
    ) as environment:
        yield environment


@activity.defn(name="execute_action_activity")
async def _classified_action_failure_activity(
    input: RunActionInput,
    _role: Role,
) -> None:
    """Record a stable user-owned action failure in Temporal history."""
    classification = RuntimeErrorClassification.user(
        kind=RuntimeErrorKind.ACTION_EXECUTION_FAILED,
        message="The synthetic action failed",
        retry_disposition=RetryDisposition.NON_RETRYABLE,
    )
    raise_application_error_from_classification(
        classification,
        build_error_transport_detail(
            classification,
            ActionErrorInfo(
                ref=input.task.ref,
                message=classification.message,
                type="SyntheticActionError",
            ),
        ),
    )


@activity.defn(
    name=_activity_name(WorkflowsManagementService.get_error_handler_workflow_id)
)
async def _legacy_missing_error_handler(
    _input: GetErrorHandlerWorkflowIDActivityInputs,
) -> None:
    """Reproduce the platform-classified handler lookup failure being replaced."""
    raise_application_error_from_classification(
        RuntimeErrorClassification.platform(
            kind=RuntimeErrorKind.RUNTIME_UNCLASSIFIED,
            message="Tracecat could not resolve the configured error handler",
            retry_disposition=RetryDisposition.NON_RETRYABLE,
        )
    )


@workflow.defn(name="DSLWorkflow", sandboxed=False)
class _LegacyHandlerTerminalWorkflow(DSLWorkflow):
    """Capture the former handler-terminal behavior under the production type."""

    @workflow.run
    async def run(self, args: DSLRunArgs) -> StoredObject:
        return await super().run(args)

    async def _handle_application_error(
        self,
        args: DSLRunArgs,
        error: ApplicationError,
        *,
        stamp_terminal_owner: bool,
    ) -> Never:
        try:
            await self._get_error_handler_workflow_id(args)
        except Exception as handler_error:
            if stamp_terminal_owner:
                self._upsert_terminal_error_owner(handler_error)
            raise handler_error from error
        raise AssertionError("The synthetic handler lookup should fail")


def _handler_failure_run_args() -> DSLRunArgs:
    wf_id = WorkflowUUID.new_uuid4()
    return DSLRunArgs(
        role=Role(
            type="service",
            service_id="tracecat-runner",
            workspace_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
        ),
        wf_id=wf_id,
        dsl=DSLInput(
            title="Error handler replay probe",
            description="Capture error-handler failure behavior",
            entrypoint=DSLEntrypoint(ref="run"),
            actions=[
                ActionStatement(
                    ref="run",
                    action="core.noop",
                    args={},
                )
            ],
            error_handler="synthetic-missing-handler",
        ),
        trigger_inputs=InlineObject(data={"source": "replay-test"}),
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "test"},
            actions={"core.noop": "tracecat_registry"},
        ),
        time_anchor=datetime(2026, 1, 1, tzinfo=UTC),
    )


async def _record_handler_failure(
    temporal_client: Client,
    workflow_class: type[DSLWorkflow],
) -> tuple[WorkflowHandle[Any, Any], WorkflowFailureError]:
    task_queue = f"dsl-handler-replay-{uuid.uuid4()}"
    run_args = _handler_failure_run_args()
    with ThreadPoolExecutor(max_workers=4) as executor:
        async with (
            Worker(
                client=temporal_client,
                task_queue=task_queue,
                activities=[
                    _disable_workflow_concurrency_limits,
                    _unlimited_run_limits,
                    DSLActivities.compile_dsl_dependencies_activity,
                    _legacy_missing_error_handler,
                ],
                workflows=[workflow_class],
                workflow_runner=new_sandbox_runner(),
                interceptors=[RuntimeErrorAttributionInterceptor()],
                activity_executor=executor,
            ),
            Worker(
                client=temporal_client,
                task_queue=config.TRACECAT__EXECUTOR_QUEUE,
                activities=[_classified_action_failure_activity],
            ),
        ):
            handle = await temporal_client.start_workflow(
                "DSLWorkflow",
                run_args,
                id=generate_exec_id(run_args.wf_id),
                task_queue=task_queue,
                execution_timeout=timedelta(seconds=30),
            )
            with pytest.raises(WorkflowFailureError) as exc_info:
                await handle.result()
    return handle, exc_info.value


@pytest.mark.anyio
async def test_dsl_workflow_classifies_missing_workspace_inside_run(
    temporal_client: Client,
) -> None:
    """Classify missing workspace data in a real sandboxed workflow instance."""
    task_queue = f"dsl-workflow-bootstrap-{uuid.uuid4()}"
    wf_id = WorkflowUUID.new_uuid4()
    run_args = DSLRunArgs(
        role=Role(type="service", service_id="tracecat-runner"),
        wf_id=wf_id,
    )

    async with Worker(
        client=temporal_client,
        task_queue=task_queue,
        workflows=[DSLWorkflow],
        workflow_runner=new_sandbox_runner(),
        interceptors=[RuntimeErrorAttributionInterceptor()],
    ):
        handle = await temporal_client.start_workflow(
            DSLWorkflow.run,
            run_args,
            id=generate_exec_id(wf_id),
            task_queue=task_queue,
            execution_timeout=timedelta(seconds=30),
        )
        with pytest.raises(WorkflowFailureError) as exc_info:
            await handle.result()

    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.kind is RuntimeErrorKind.WORKFLOW_BOOTSTRAP_INVALID_DATA
    history = await handle.fetch_history()
    patch_ids = await recorded_patch_ids(temporal_client, history)
    assert WorkflowPatch.RUNTIME_ERROR_ATTRIBUTION_INTERCEPTOR.value in patch_ids


@pytest.mark.anyio
async def test_dsl_workflow_replays_legacy_subflow_failure_history(
    temporal_client: Client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Replay a marker-free, pre-classification activity failure history."""
    task_queue = f"dsl-workflow-replay-{uuid.uuid4()}"
    wf_id = WorkflowUUID.new_uuid4()
    run_args = DSLRunArgs(
        role=Role(
            type="service",
            service_id="tracecat-runner",
            workspace_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
        ),
        wf_id=wf_id,
        dsl=DSLInput(
            title="Legacy replay probe",
            description="Capture an unclassified subflow preparation failure",
            entrypoint=DSLEntrypoint(ref="call_child"),
            actions=[
                ActionStatement(
                    ref="call_child",
                    action="core.workflow.execute",
                    args={"workflow_alias": "missing-child"},
                )
            ],
        ),
        trigger_inputs=InlineObject(data={"source": "replay-test"}),
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "test"},
            actions={},
        ),
        time_anchor=datetime(2026, 1, 1, tzinfo=UTC),
    )

    current_patched = workflow_module.workflow.patched

    def legacy_patched(patch_id: str) -> bool:
        """Keep the captured history older than the owner-timing patch."""
        if patch_id == WorkflowPatch.ERROR_OWNER_AFTER_HANDLER:
            return False
        return current_patched(patch_id)

    with monkeypatch.context() as legacy_worker:
        legacy_worker.setattr(workflow_module.workflow, "patched", legacy_patched)
        legacy_worker.setattr(
            workflow_module,
            "_raise_workflow_application_error",
            _raise_legacy_workflow_application_error,
        )
        legacy_worker.setattr(
            DSLWorkflow,
            "_upsert_terminal_error_owner",
            staticmethod(_ignore_terminal_error_owner),
        )
        with ThreadPoolExecutor(max_workers=4) as executor:
            async with Worker(
                client=temporal_client,
                task_queue=task_queue,
                activities=[
                    _disable_workflow_concurrency_limits,
                    _unlimited_run_limits,
                    DSLActivities.compile_dsl_dependencies_activity,
                    _legacy_prepare_subflow_activity,
                    WorkflowsManagementService.get_error_handler_workflow_id,
                ],
                workflows=[DSLWorkflow],
                workflow_runner=new_sandbox_runner(),
                activity_executor=executor,
            ):
                handle = await temporal_client.start_workflow(
                    DSLWorkflow.run,
                    run_args,
                    id=generate_exec_id(wf_id),
                    task_queue=task_queue,
                    execution_timeout=timedelta(seconds=30),
                )
                with pytest.raises(WorkflowFailureError) as exc_info:
                    await handle.result()

    history = await handle.fetch_history()
    assert extract_error_classification(exc_info.value) is None
    patch_ids = await recorded_patch_ids(temporal_client, history)
    assert WorkflowPatch.ERROR_OWNER_SEARCH_ATTRIBUTE not in patch_ids
    assert WorkflowPatch.ERROR_OWNER_AFTER_HANDLER not in patch_ids

    replay_result = await Replayer(
        workflows=[DSLWorkflow],
        workflow_runner=new_sandbox_runner(),
        data_converter=temporal_client.data_converter,
        interceptors=[RuntimeErrorAttributionInterceptor()],
    ).replay_workflow(history, raise_on_replay_failure=False)
    assert replay_result.replay_failure is None


@pytest.mark.anyio
async def test_dsl_workflow_handler_failure_preserves_original_with_one_upsert(
    replay_env: WorkflowEnvironment,
) -> None:
    """New histories keep the causal failure and one terminal owner upsert."""
    temporal_client = replay_env.client
    handle, recorded_failure = await _record_handler_failure(
        temporal_client,
        DSLWorkflow,
    )

    recorded_classification = extract_error_classification(recorded_failure)
    assert recorded_classification is not None
    assert recorded_classification.owner is RuntimeErrorOwner.USER
    assert recorded_classification.kind is RuntimeErrorKind.ACTION_EXECUTION_FAILED
    history = await handle.fetch_history()
    patch_ids = await recorded_patch_ids(temporal_client, history)
    assert WorkflowPatch.PRESERVE_ORIGINAL_ERROR_AFTER_HANDLER_FAILURE in patch_ids
    activity_failure_events = [
        event
        for event in history.events
        if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_FAILED
    ]
    assert len(activity_failure_events) == 2
    handler_failure_event = activity_failure_events[-1]
    terminal_events = [
        event.event_type
        for event in history.events
        if event.event_id > handler_failure_event.event_id
        if (
            event.event_type == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_FAILED
            or (
                event.event_type
                == EventType.EVENT_TYPE_UPSERT_WORKFLOW_SEARCH_ATTRIBUTES
                and TemporalSearchAttr.ERROR_OWNER.value
                in event.upsert_workflow_search_attributes_event_attributes.search_attributes.indexed_fields
            )
        )
    ]
    assert terminal_events == [
        EventType.EVENT_TYPE_UPSERT_WORKFLOW_SEARCH_ATTRIBUTES,
        EventType.EVENT_TYPE_WORKFLOW_EXECUTION_FAILED,
    ]
    recorded_error = await temporal_client.data_converter.decode_failure(
        history.events[-1].workflow_execution_failed_event_attributes.failure
    )
    terminal_classification = extract_error_classification(recorded_error)
    assert terminal_classification is not None
    assert terminal_classification.owner is RuntimeErrorOwner.USER
    assert terminal_classification.kind is RuntimeErrorKind.ACTION_EXECUTION_FAILED
    assert (await handle.describe()).typed_search_attributes.get(
        TemporalSearchAttr.ERROR_OWNER.key
    ) == RuntimeErrorOwner.USER.value


@pytest.mark.anyio
async def test_dsl_workflow_replays_handler_terminal_replacement_history(
    replay_env: WorkflowEnvironment,
) -> None:
    """The preservation patch replays the exact former terminal command path."""
    temporal_client = replay_env.client
    handle, recorded_failure = await _record_handler_failure(
        temporal_client,
        _LegacyHandlerTerminalWorkflow,
    )

    recorded_classification = extract_error_classification(recorded_failure)
    assert recorded_classification is not None
    assert recorded_classification.owner is RuntimeErrorOwner.PLATFORM
    history = await handle.fetch_history()
    activity_failure_events = [
        event
        for event in history.events
        if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_FAILED
    ]
    assert len(activity_failure_events) == 2
    handler_failure_event = activity_failure_events[-1]
    terminal_events = [
        event.event_type
        for event in history.events
        if event.event_id > handler_failure_event.event_id
        if (
            event.event_type == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_FAILED
            or (
                event.event_type
                == EventType.EVENT_TYPE_UPSERT_WORKFLOW_SEARCH_ATTRIBUTES
                and TemporalSearchAttr.ERROR_OWNER.value
                in event.upsert_workflow_search_attributes_event_attributes.search_attributes.indexed_fields
            )
        )
    ]
    assert terminal_events == [
        EventType.EVENT_TYPE_UPSERT_WORKFLOW_SEARCH_ATTRIBUTES,
        EventType.EVENT_TYPE_UPSERT_WORKFLOW_SEARCH_ATTRIBUTES,
        EventType.EVENT_TYPE_WORKFLOW_EXECUTION_FAILED,
    ]
    recorded_error = await temporal_client.data_converter.decode_failure(
        history.events[-1].workflow_execution_failed_event_attributes.failure
    )
    terminal_classification = extract_error_classification(recorded_error)
    assert terminal_classification is not None
    assert terminal_classification.owner is RuntimeErrorOwner.PLATFORM
    assert terminal_classification.kind is RuntimeErrorKind.RUNTIME_UNCLASSIFIED
    assert (await handle.describe()).typed_search_attributes.get(
        TemporalSearchAttr.ERROR_OWNER.key
    ) == RuntimeErrorOwner.USER.value

    replay_result = await Replayer(
        workflows=[DSLWorkflow],
        workflow_runner=new_sandbox_runner(),
        data_converter=temporal_client.data_converter,
        interceptors=[RuntimeErrorAttributionInterceptor()],
    ).replay_workflow(history, raise_on_replay_failure=False)
    assert replay_result.replay_failure is None


@activity.defn(name="execute_action_activity")
async def _stub_noop_action_activity(
    input: RunActionInput,
    _role: Role,
) -> StoredObject:
    """Return a deterministic inline result for replay and retry tests."""
    return InlineObject(
        data={
            "ref": input.task.ref,
            "env": input.run_context.environment,
            "ok": True,
        }
    )


def _idempotent_retry_replay_run_args() -> DSLRunArgs:
    """Build a workflow covering the non-subflow idempotent activity call sites."""
    wf_id = WorkflowUUID.new_uuid4()
    return DSLRunArgs(
        role=Role(
            type="service",
            service_id="tracecat-runner",
            workspace_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
        ),
        wf_id=wf_id,
        dsl=DSLInput(
            title="Idempotent retry replay probe",
            description="Cover normalize, env expr, retry_until, run_if, scatter/gather, returns",
            entrypoint=DSLEntrypoint(
                ref="setup_step",
                expects={
                    "env_name": ExpectedField(type="str", default="prod"),
                    "items": ExpectedField(type="list[str]", default=["x"]),
                    "empty_items": ExpectedField(type="list[str]", default=[]),
                },
            ),
            actions=[
                ActionStatement(
                    ref="setup_step",
                    action="core.noop",
                    environment="${{ TRIGGER.env_name }}",
                    args={},
                    retry_policy=ActionRetryPolicy(
                        retry_until="${{ ACTIONS.setup_step.result.ok == True }}"
                    ),
                ),
                ActionStatement(
                    ref="gated_step",
                    action="core.noop",
                    depends_on=["setup_step"],
                    run_if="${{ ACTIONS.setup_step.result.ok == True }}",
                    args={},
                ),
                ActionStatement(
                    ref="scatter_items",
                    action="core.transform.scatter",
                    depends_on=["gated_step"],
                    args=ScatterArgs(collection="${{ TRIGGER.items }}").model_dump(),
                ),
                ActionStatement(
                    ref="process_item",
                    action="core.noop",
                    depends_on=["scatter_items"],
                    args={"item": "${{ ACTIONS.scatter_items.result }}"},
                ),
                ActionStatement(
                    ref="gather_items",
                    action="core.transform.gather",
                    depends_on=["process_item"],
                    args=GatherArgs(
                        items="${{ ACTIONS.process_item.result }}"
                    ).model_dump(),
                ),
                ActionStatement(
                    ref="scatter_empty",
                    action="core.transform.scatter",
                    depends_on=["gather_items"],
                    args=ScatterArgs(
                        collection="${{ TRIGGER.empty_items }}"
                    ).model_dump(),
                ),
                ActionStatement(
                    ref="process_empty",
                    action="core.noop",
                    depends_on=["scatter_empty"],
                    args={},
                ),
                ActionStatement(
                    ref="gather_empty",
                    action="core.transform.gather",
                    depends_on=["process_empty"],
                    args=GatherArgs(
                        items="${{ ACTIONS.process_empty.result }}"
                    ).model_dump(),
                ),
            ],
            returns={
                "gathered": "${{ ACTIONS.gather_items.result }}",
                "empty_gathered": "${{ ACTIONS.gather_empty.result }}",
                "env": "${{ ACTIONS.setup_step.result.env }}",
            },
        ),
        trigger_inputs=InlineObject(data={"items": ["a", "b"]}),
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "test"},
            actions={"core.noop": "tracecat_registry"},
        ),
        time_anchor=datetime(2026, 1, 1, tzinfo=UTC),
    )


def _scatter_only_run_args(collection_expr: str) -> DSLRunArgs:
    """Build a minimal scatter/gather workflow for retry policy tests."""
    wf_id = WorkflowUUID.new_uuid4()
    return DSLRunArgs(
        role=Role(
            type="service",
            service_id="tracecat-runner",
            workspace_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
        ),
        wf_id=wf_id,
        dsl=DSLInput(
            title="Scatter retry probe",
            description="Verify scatter activity retry vs fail-fast behavior",
            entrypoint=DSLEntrypoint(ref="scatter_items"),
            actions=[
                ActionStatement(
                    ref="scatter_items",
                    action="core.transform.scatter",
                    args=ScatterArgs(collection=collection_expr).model_dump(),
                ),
                ActionStatement(
                    ref="process_item",
                    action="core.noop",
                    depends_on=["scatter_items"],
                    args={"item": "${{ ACTIONS.scatter_items.result }}"},
                ),
                ActionStatement(
                    ref="gather_items",
                    action="core.transform.gather",
                    depends_on=["process_item"],
                    args=GatherArgs(
                        items="${{ ACTIONS.process_item.result }}"
                    ).model_dump(),
                ),
            ],
            returns="${{ ACTIONS.gather_items.result }}",
        ),
        trigger_inputs=InlineObject(data={"items": ["a", "b"]}),
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "test"},
            actions={"core.noop": "tracecat_registry"},
        ),
        time_anchor=datetime(2026, 1, 1, tzinfo=UTC),
    )


_IDEMPOTENT_ACTIVITY_TYPES = frozenset(
    {
        "normalize_trigger_inputs_activity",
        "evaluate_single_expression_activity",
        "handle_scatter_input_activity",
        "evaluate_templated_object_activity",
        "finalize_gather_activity",
        "resolve_return_expression_activity",
    }
)


@pytest.mark.anyio
async def test_dsl_workflow_replays_fail_fast_history_under_idempotent_retry_policy(
    replay_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Histories recorded under fail_fast replay cleanly with activity:retry_idempotent."""
    temporal_client = replay_env.client
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False, raising=False
    )
    monkeypatch.setattr(object_module, "_object_storage", None)

    activities = [
        _disable_workflow_concurrency_limits,
        _unlimited_run_limits,
        DSLActivities.compile_dsl_dependencies_activity,
        DSLActivities.normalize_trigger_inputs_activity,
        DSLActivities.evaluate_single_expression_activity,
        DSLActivities.evaluate_templated_object_activity,
        DSLActivities.handle_scatter_input_activity,
        DSLActivities.finalize_gather_activity,
        DSLActivities.noop_gather_action_activity,
        DSLActivities.resolve_return_expression_activity,
    ]

    async def _run_once() -> tuple[Any, Any]:
        task_queue = f"dsl-retry-replay-{uuid.uuid4()}"
        run_args = _idempotent_retry_replay_run_args()
        with ThreadPoolExecutor(max_workers=4) as executor:
            async with (
                Worker(
                    client=temporal_client,
                    task_queue=task_queue,
                    activities=activities,
                    workflows=[DSLWorkflow],
                    workflow_runner=new_sandbox_runner(),
                    interceptors=[RuntimeErrorAttributionInterceptor()],
                    activity_executor=executor,
                ),
                Worker(
                    client=temporal_client,
                    task_queue=config.TRACECAT__EXECUTOR_QUEUE,
                    activities=[_stub_noop_action_activity],
                ),
            ):
                handle = await temporal_client.start_workflow(
                    DSLWorkflow.run,
                    run_args,
                    id=generate_exec_id(run_args.wf_id),
                    task_queue=task_queue,
                    execution_timeout=timedelta(seconds=60),
                )
                result = await handle.result()
                return result, await handle.fetch_history()

    # Record a pre-change history where every idempotent site uses fail_fast (max_attempts=1).
    with monkeypatch.context() as legacy_policy:
        legacy_policy.setitem(
            RETRY_POLICIES,
            "activity:retry_idempotent",
            RETRY_POLICIES["activity:fail_fast"],
        )
        legacy_result, legacy_history = await _run_once()

    assert isinstance(legacy_result, InlineObject)
    assert legacy_result.data["env"] == "prod"
    assert legacy_result.data["empty_gathered"] == []
    assert len(legacy_result.data["gathered"]) == 2

    legacy_attempts = {
        ev.activity_task_scheduled_event_attributes.activity_type.name: ev.activity_task_scheduled_event_attributes.retry_policy.maximum_attempts
        for ev in legacy_history.events
        if ev.HasField("activity_task_scheduled_event_attributes")
        and ev.activity_task_scheduled_event_attributes.activity_type.name
        in _IDEMPOTENT_ACTIVITY_TYPES
    }
    assert set(legacy_attempts) == _IDEMPOTENT_ACTIVITY_TYPES
    assert all(attempts == 1 for attempts in legacy_attempts.values())

    # Replay the legacy fail_fast history through the real retry_idempotent workflow code.
    replay_result = await Replayer(
        workflows=[DSLWorkflow],
        workflow_runner=new_sandbox_runner(),
        data_converter=temporal_client.data_converter,
        interceptors=[RuntimeErrorAttributionInterceptor()],
    ).replay_workflow(legacy_history, raise_on_replay_failure=False)
    assert replay_result.replay_failure is None

    # Confirm a fresh run under the real policy schedules max_attempts=3 on every site.
    _, fresh_history = await _run_once()
    fresh_attempts = [
        (
            ev.activity_task_scheduled_event_attributes.activity_type.name,
            ev.activity_task_scheduled_event_attributes.retry_policy.maximum_attempts,
        )
        for ev in fresh_history.events
        if ev.HasField("activity_task_scheduled_event_attributes")
        and ev.activity_task_scheduled_event_attributes.activity_type.name
        in _IDEMPOTENT_ACTIVITY_TYPES
    ]
    assert {name for name, _ in fresh_attempts} == _IDEMPOTENT_ACTIVITY_TYPES
    assert all(attempts == 3 for _, attempts in fresh_attempts)


@pytest.mark.anyio
async def test_dsl_workflow_retries_transient_scatter_activity_failure(
    replay_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient first-attempt scatter storage failure retries and completes."""
    temporal_client = replay_env.client
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False, raising=False
    )
    monkeypatch.setattr(object_module, "_object_storage", None)

    original_materialize = action_module.materialize_context
    scatter_attempts = 0

    async def _flaky_materialize(ctx: Any) -> Any:
        nonlocal scatter_attempts
        if activity.info().activity_type == "handle_scatter_input_activity":
            scatter_attempts += 1
            if scatter_attempts == 1:
                raise HTTPClientError(
                    error=RuntimeError("simulated transient storage disconnect")
                )
        return await original_materialize(ctx)

    monkeypatch.setattr(action_module, "materialize_context", _flaky_materialize)

    task_queue = f"dsl-scatter-retry-{uuid.uuid4()}"
    run_args = _scatter_only_run_args("${{ TRIGGER.items }}")
    with ThreadPoolExecutor(max_workers=4) as executor:
        async with (
            Worker(
                client=temporal_client,
                task_queue=task_queue,
                activities=[
                    _disable_workflow_concurrency_limits,
                    _unlimited_run_limits,
                    DSLActivities.compile_dsl_dependencies_activity,
                    DSLActivities.handle_scatter_input_activity,
                    DSLActivities.evaluate_templated_object_activity,
                    DSLActivities.finalize_gather_activity,
                    DSLActivities.noop_gather_action_activity,
                    DSLActivities.resolve_return_expression_activity,
                ],
                workflows=[DSLWorkflow],
                workflow_runner=new_sandbox_runner(),
                interceptors=[RuntimeErrorAttributionInterceptor()],
                activity_executor=executor,
            ),
            Worker(
                client=temporal_client,
                task_queue=config.TRACECAT__EXECUTOR_QUEUE,
                activities=[_stub_noop_action_activity],
            ),
        ):
            handle = await temporal_client.start_workflow(
                DSLWorkflow.run,
                run_args,
                id=generate_exec_id(run_args.wf_id),
                task_queue=task_queue,
                execution_timeout=timedelta(seconds=60),
            )
            result = await handle.result()
            history = await handle.fetch_history()

    assert scatter_attempts == 2
    assert isinstance(result, InlineObject)
    assert len(result.data) == 2

    scatter_scheduled_ids = {
        ev.event_id
        for ev in history.events
        if ev.HasField("activity_task_scheduled_event_attributes")
        and ev.activity_task_scheduled_event_attributes.activity_type.name
        == "handle_scatter_input_activity"
    }
    started_attempts = [
        ev.activity_task_started_event_attributes.attempt
        for ev in history.events
        if ev.HasField("activity_task_started_event_attributes")
        and ev.activity_task_started_event_attributes.scheduled_event_id
        in scatter_scheduled_ids
    ]
    assert started_attempts == [2]


@pytest.mark.anyio
async def test_dsl_workflow_scatter_user_expression_error_fails_on_first_attempt(
    replay_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """User expression errors in scatter still fail fast on attempt 1."""
    temporal_client = replay_env.client
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False, raising=False
    )
    monkeypatch.setattr(object_module, "_object_storage", None)

    @activity.defn(
        name=_activity_name(WorkflowsManagementService.get_error_handler_workflow_id)
    )
    async def _no_error_handler(
        _input: GetErrorHandlerWorkflowIDActivityInputs,
    ) -> None:
        return None

    task_queue = f"dsl-scatter-user-err-{uuid.uuid4()}"
    # Non-iterable scalar triggers TracecatExpressionError -> non_retryable user ApplicationError.
    run_args = _scatter_only_run_args("${{ 123 }}")
    with ThreadPoolExecutor(max_workers=4) as executor:
        async with (
            Worker(
                client=temporal_client,
                task_queue=task_queue,
                activities=[
                    _disable_workflow_concurrency_limits,
                    _unlimited_run_limits,
                    DSLActivities.compile_dsl_dependencies_activity,
                    DSLActivities.handle_scatter_input_activity,
                    _no_error_handler,
                ],
                workflows=[DSLWorkflow],
                workflow_runner=new_sandbox_runner(),
                interceptors=[RuntimeErrorAttributionInterceptor()],
                activity_executor=executor,
            ),
        ):
            handle = await temporal_client.start_workflow(
                DSLWorkflow.run,
                run_args,
                id=generate_exec_id(run_args.wf_id),
                task_queue=task_queue,
                execution_timeout=timedelta(seconds=60),
            )
            with pytest.raises(WorkflowFailureError) as exc_info:
                await handle.result()
            history = await handle.fetch_history()

    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.kind is RuntimeErrorKind.WORKFLOW_EXPRESSION_INVALID

    scatter_scheduled_ids = {
        ev.event_id
        for ev in history.events
        if ev.HasField("activity_task_scheduled_event_attributes")
        and ev.activity_task_scheduled_event_attributes.activity_type.name
        == "handle_scatter_input_activity"
    }
    started_attempts = [
        ev.activity_task_started_event_attributes.attempt
        for ev in history.events
        if ev.HasField("activity_task_started_event_attributes")
        and ev.activity_task_started_event_attributes.scheduled_event_id
        in scatter_scheduled_ids
    ]
    assert started_attempts == [1]


@pytest.mark.anyio
async def test_dsl_workflow_replays_10s_normalize_timeout_history_under_60s_timeout(
    replay_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Histories recorded with 10s normalize timeout replay cleanly under 60s timeout."""
    temporal_client = replay_env.client
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False, raising=False
    )
    monkeypatch.setattr(object_module, "_object_storage", None)

    activities = [
        _disable_workflow_concurrency_limits,
        _unlimited_run_limits,
        DSLActivities.compile_dsl_dependencies_activity,
        DSLActivities.normalize_trigger_inputs_activity,
        DSLActivities.evaluate_single_expression_activity,
        DSLActivities.evaluate_templated_object_activity,
        DSLActivities.handle_scatter_input_activity,
        DSLActivities.finalize_gather_activity,
        DSLActivities.noop_gather_action_activity,
        DSLActivities.resolve_return_expression_activity,
    ]

    async def _run_once() -> Any:
        task_queue = f"dsl-normalize-timeout-replay-{uuid.uuid4()}"
        run_args = _idempotent_retry_replay_run_args()
        with ThreadPoolExecutor(max_workers=4) as executor:
            async with (
                Worker(
                    client=temporal_client,
                    task_queue=task_queue,
                    activities=activities,
                    workflows=[DSLWorkflow],
                    workflow_runner=new_sandbox_runner(),
                    interceptors=[RuntimeErrorAttributionInterceptor()],
                    activity_executor=executor,
                ),
                Worker(
                    client=temporal_client,
                    task_queue=config.TRACECAT__EXECUTOR_QUEUE,
                    activities=[_stub_noop_action_activity],
                ),
            ):
                handle = await temporal_client.start_workflow(
                    DSLWorkflow.run,
                    run_args,
                    id=generate_exec_id(run_args.wf_id),
                    task_queue=task_queue,
                    execution_timeout=timedelta(seconds=60),
                )
                await handle.result()
                return await handle.fetch_history()

    real_execute_activity = workflow_module.workflow.execute_activity

    def _legacy_10s_execute_activity(
        activity_fn: Any, *args: Any, **kwargs: Any
    ) -> Any:
        if activity_fn is DSLActivities.normalize_trigger_inputs_activity:
            kwargs = {**kwargs, "start_to_close_timeout": timedelta(seconds=10)}
        return real_execute_activity(activity_fn, *args, **kwargs)

    with monkeypatch.context() as legacy_timeout:
        legacy_timeout.setattr(
            workflow_module.workflow,
            "execute_activity",
            _legacy_10s_execute_activity,
        )
        legacy_history = await _run_once()

    legacy_normalize = next(
        ev.activity_task_scheduled_event_attributes
        for ev in legacy_history.events
        if ev.HasField("activity_task_scheduled_event_attributes")
        and ev.activity_task_scheduled_event_attributes.activity_type.name
        == "normalize_trigger_inputs_activity"
    )
    assert legacy_normalize.start_to_close_timeout.ToTimedelta() == timedelta(
        seconds=10
    )

    replay_result = await Replayer(
        workflows=[DSLWorkflow],
        workflow_runner=new_sandbox_runner(),
        data_converter=temporal_client.data_converter,
        interceptors=[RuntimeErrorAttributionInterceptor()],
    ).replay_workflow(legacy_history, raise_on_replay_failure=False)
    assert replay_result.replay_failure is None

    fresh_history = await _run_once()
    fresh_normalize = next(
        ev.activity_task_scheduled_event_attributes
        for ev in fresh_history.events
        if ev.HasField("activity_task_scheduled_event_attributes")
        and ev.activity_task_scheduled_event_attributes.activity_type.name
        == "normalize_trigger_inputs_activity"
    )
    assert fresh_normalize.start_to_close_timeout.ToTimedelta() == timedelta(seconds=60)


def _not_started_replay_run_args() -> DSLRunArgs:
    """Minimal single-action workflow for NotStarted replay tests."""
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
            title="NotStarted replay probe",
            description="Verify pre-patch and NotStarted replay determinism",
            entrypoint=DSLEntrypoint(ref="step_a"),
            actions=[
                ActionStatement(
                    ref="step_a",
                    action="core.noop",
                    args={"value": "hello"},
                    retry_policy=ActionRetryPolicy(max_attempts=3, timeout=30),
                )
            ],
            returns="${{ ACTIONS.step_a.result }}",
        ),
        trigger_inputs=InlineObject(data={"hello": "world"}),
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "test"},
            actions={"core.noop": "tracecat_registry"},
        ),
        time_anchor=datetime(2026, 1, 1, tzinfo=UTC),
    )


@pytest.mark.anyio
async def test_dsl_workflow_replays_pre_not_started_retry_history(
    replay_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-patch histories without ACTION_NOT_STARTED_RETRY replay cleanly."""
    temporal_client = replay_env.client
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False, raising=False
    )
    monkeypatch.setattr(object_module, "_object_storage", None)

    seen_opt_in: list[bool] = []

    @activity.defn(name="execute_action_activity")
    async def _recording_action_activity(
        input: RunActionInput,
        _role: Role,
    ) -> StoredObject:
        seen_opt_in.append(input.return_not_started)
        return InlineObject(data={"ok": True})

    task_queue = f"dsl-pre-not-started-replay-{uuid.uuid4()}"
    run_args = _not_started_replay_run_args()
    real_patched = workflow_module.workflow.patched

    with (
        monkeypatch.context() as pre_patch,
        ThreadPoolExecutor(max_workers=4) as executor,
    ):
        pre_patch.setattr(
            workflow_module.workflow,
            "patched",
            lambda patch_id: (
                False
                if patch_id == WorkflowPatch.ACTION_NOT_STARTED_RETRY
                else real_patched(patch_id)
            ),
        )
        async with (
            Worker(
                client=temporal_client,
                task_queue=task_queue,
                activities=[
                    _disable_workflow_concurrency_limits,
                    _unlimited_run_limits,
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
                client=temporal_client,
                task_queue=config.TRACECAT__EXECUTOR_QUEUE,
                activities=[_recording_action_activity],
            ),
        ):
            handle = await temporal_client.start_workflow(
                DSLWorkflow.run,
                run_args,
                id=generate_exec_id(run_args.wf_id),
                task_queue=task_queue,
                execution_timeout=timedelta(seconds=60),
            )
            await handle.result()
            pre_patch_history = await handle.fetch_history()

    assert seen_opt_in == [False]
    assert WorkflowPatch.ACTION_NOT_STARTED_RETRY.value not in (
        await recorded_patch_ids(temporal_client, pre_patch_history)
    )

    replay_result = await Replayer(
        workflows=[DSLWorkflow],
        workflow_runner=new_sandbox_runner(),
        data_converter=temporal_client.data_converter,
        interceptors=[RuntimeErrorAttributionInterceptor()],
    ).replay_workflow(pre_patch_history, raise_on_replay_failure=False)
    assert replay_result.replay_failure is None


@pytest.mark.anyio
async def test_dsl_workflow_replays_not_started_retry_history(
    replay_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """New-path histories with a NotStarted round and backoff timer replay cleanly."""
    temporal_client = replay_env.client
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False, raising=False
    )
    monkeypatch.setattr(object_module, "_object_storage", None)
    monkeypatch.setattr(
        config, "TRACECAT__ACTION_NOT_STARTED_INITIAL_BACKOFF_SECONDS", 0.05
    )
    monkeypatch.setattr(config, "TRACECAT__ACTION_NOT_STARTED_MAX_BACKOFF_SECONDS", 0.1)

    dispatches: list[tuple[bool, int]] = []

    @activity.defn(name="execute_action_activity")
    async def _not_started_once_activity(
        input: RunActionInput,
        _role: Role,
    ) -> StoredObject | NotStarted:
        dispatches.append((input.return_not_started, input.not_started_attempts))
        if len(dispatches) == 1:
            return NotStarted(attempt=1)
        return InlineObject(data={"recovered": True})

    task_queue = f"dsl-not-started-replay-{uuid.uuid4()}"
    run_args = _not_started_replay_run_args()
    with ThreadPoolExecutor(max_workers=4) as executor:
        async with (
            Worker(
                client=temporal_client,
                task_queue=task_queue,
                activities=[
                    _disable_workflow_concurrency_limits,
                    _unlimited_run_limits,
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
                client=temporal_client,
                task_queue=config.TRACECAT__EXECUTOR_QUEUE,
                activities=[_not_started_once_activity],
            ),
        ):
            handle = await temporal_client.start_workflow(
                DSLWorkflow.run,
                run_args,
                id=generate_exec_id(run_args.wf_id),
                task_queue=task_queue,
                execution_timeout=timedelta(seconds=60),
            )
            await handle.result()
            history = await handle.fetch_history()

    assert dispatches == [(True, 0), (True, 1)]
    assert WorkflowPatch.ACTION_NOT_STARTED_RETRY.value in (
        await recorded_patch_ids(temporal_client, history)
    )
    assert any(
        ev.event_type is EventType.EVENT_TYPE_TIMER_STARTED for ev in history.events
    )

    replay_result = await Replayer(
        workflows=[DSLWorkflow],
        workflow_runner=new_sandbox_runner(),
        data_converter=temporal_client.data_converter,
        interceptors=[RuntimeErrorAttributionInterceptor()],
    ).replay_workflow(history, raise_on_replay_failure=False)
    assert replay_result.replay_failure is None
