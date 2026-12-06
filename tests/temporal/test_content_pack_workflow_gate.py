"""Temporal tests for the built-in content-pack workflow start-of-run gate.

Verifies Round 4-5 items 5, 6, and 14:
- Custom workflows (``content_pack_alias=None``) pay zero extra activities and
  record no content-pack patch marker.
- Built-in workflows run one start-of-run availability activity behind
  ``WorkflowPatch.CONTENT_PACK_AVAILABILITY_GATE`` after the run environment
  resolves and before any action executes.
- When a required connection is missing, the run fails non-retryably with zero
  actions executed and the reason recorded in the failure.
- Covers both push dispatch (API/MCP/child) and pull dispatch (schedules via
  ``get_workflow_definition_activity``).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from temporalio import activity, workflow
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from tests.shared import recorded_patch_ids
from tracecat import config
from tracecat.auth.types import Role
from tracecat.content_pack.workflow_gate import (
    CheckContentPackWorkflowAvailabilityInput,
)
from tracecat.dsl._converter import get_data_converter
from tracecat.dsl.action import (
    DSLActivities,
    EvaluateTemplatedObjectActivityInput,
    materialize_context,
)
from tracecat.dsl.common import DSLEntrypoint, DSLInput, DSLRunArgs
from tracecat.dsl.init_activities import RunLimitsSnapshot
from tracecat.dsl.schemas import ActionStatement, DSLConfig, RunActionInput
from tracecat.dsl.worker import new_sandbox_runner
from tracecat.dsl.workflow import DSLWorkflow
from tracecat.expressions.eval import eval_templated_object
from tracecat.identifiers import OrganizationID
from tracecat.identifiers.workflow import WorkflowUUID, generate_exec_id
from tracecat.registry.lock.types import RegistryLock
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorClassification,
    RuntimeErrorKind,
)
from tracecat.storage.object import InlineObject, StoredObject
from tracecat.temporal.errors import (
    extract_error_classification,
    raise_application_error_from_classification,
)
from tracecat.temporal.patches import WorkflowPatch
from tracecat.workflow.management.schemas import (
    GetWorkflowDefinitionActivityInputs,
    WorkflowDefinitionActivityResult,
)

pytestmark = [pytest.mark.temporal, pytest.mark.integration, pytest.mark.anyio]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _simple_dsl(*, environment: str = "default") -> DSLInput:
    return DSLInput(
        title="CrowdStrike device inventory",
        description="Synthetic probe workflow",
        entrypoint=DSLEntrypoint(ref="step_1"),
        config=DSLConfig(environment=environment),
        actions=[ActionStatement(ref="step_1", action="core.noop")],
        returns="${{ ACTIONS.step_1.result }}",
    )


def _role() -> Role:
    return Role(
        type="service",
        service_id="tracecat-runner",
        workspace_id=uuid4(),
        organization_id=uuid4(),
    )


async def test_custom_workflow_pays_zero_availability_activities() -> None:
    availability_calls: list[CheckContentPackWorkflowAvailabilityInput] = []
    action_calls: list[str] = []

    @activity.defn(name="resolve_run_limits_activity")
    async def _limits(_org_id: OrganizationID) -> RunLimitsSnapshot:
        return RunLimitsSnapshot()

    @activity.defn(name="check_content_pack_workflow_availability_activity")
    async def _availability(
        input: CheckContentPackWorkflowAvailabilityInput,
    ) -> None:
        availability_calls.append(input)

    @activity.defn(name="execute_action_activity")
    async def _execute_action(input: RunActionInput, _role: Role) -> StoredObject:
        action_calls.append(input.task.ref)
        return InlineObject(data={"ok": True})

    @activity.defn(name="resolve_return_expression_activity")
    async def _resolve_return(
        input: EvaluateTemplatedObjectActivityInput,
    ) -> StoredObject:
        operand = await materialize_context(input.operand)
        return InlineObject(data=eval_templated_object(input.obj, operand=operand))

    @activity.defn(name="get_error_handler_workflow_id_activity")
    async def _no_error_handler(*_args: object) -> None:
        return None

    wf_id = WorkflowUUID.new_uuid4()
    args = DSLRunArgs(
        role=_role(),
        wf_id=wf_id,
        dsl=_simple_dsl(),
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "test"},
            actions={"core.noop": "tracecat_registry"},
        ),
        time_anchor=datetime(2026, 1, 1, tzinfo=UTC),
        content_pack_alias=None,
    )

    task_queue = f"test-content-pack-gate-{uuid4()}"
    async with await WorkflowEnvironment.start_local(
        data_converter=get_data_converter(),
        dev_server_log_level="error",
    ) as env:
        async with (
            Worker(
                env.client,
                task_queue=task_queue,
                workflows=[DSLWorkflow],
                activities=[
                    _limits,
                    _availability,
                    _resolve_return,
                    _no_error_handler,
                    DSLActivities.compile_dsl_dependencies_activity,
                ],
                workflow_runner=new_sandbox_runner(),
            ),
            Worker(
                env.client,
                task_queue=config.TRACECAT__EXECUTOR_QUEUE,
                activities=[_execute_action],
            ),
        ):
            handle = await env.client.start_workflow(
                "DSLWorkflow",
                args,
                id=generate_exec_id(wf_id),
                task_queue=task_queue,
                execution_timeout=timedelta(seconds=30),
                result_type=InlineObject,
            )
            result = await handle.result()
            history = await handle.fetch_history()
            patch_ids = await recorded_patch_ids(env.client, history)

    assert result == InlineObject(data={"ok": True})
    assert availability_calls == []
    assert action_calls == ["step_1"]
    assert WorkflowPatch.CONTENT_PACK_AVAILABILITY_GATE.value not in patch_ids


async def test_builtin_workflow_unavailable_fails_non_retryably_with_zero_actions() -> (
    None
):
    availability_calls: list[CheckContentPackWorkflowAvailabilityInput] = []
    action_calls: list[str] = []

    @activity.defn(name="resolve_run_limits_activity")
    async def _limits(_org_id: OrganizationID) -> RunLimitsSnapshot:
        return RunLimitsSnapshot()

    @activity.defn(name="check_content_pack_workflow_availability_activity")
    async def _availability(
        input: CheckContentPackWorkflowAvailabilityInput,
    ) -> None:
        availability_calls.append(input)
        classification = RuntimeErrorClassification.user(
            kind=RuntimeErrorKind.WORKFLOW_CONTENT_PACK_UNAVAILABLE,
            message=(
                f"Built-in workflow 'CrowdStrike device inventory' "
                f"({input.workflow_alias}) is unavailable in environment "
                f"'{input.environment}': connect CrowdStrike Falcon."
            ),
            retry_disposition=RetryDisposition.NON_RETRYABLE,
        )
        raise_application_error_from_classification(
            classification,
            {
                "code": "content_pack_workflow_unavailable",
                "workflow_alias": input.workflow_alias,
                "environment": input.environment,
                "missing_connections": ["crowdstrike"],
            },
        )

    @activity.defn(name="execute_action_activity")
    async def _execute_action(input: RunActionInput, _role: Role) -> StoredObject:
        action_calls.append(input.task.ref)
        return InlineObject(data={"ok": True})

    @activity.defn(name="resolve_return_expression_activity")
    async def _resolve_return(
        input: EvaluateTemplatedObjectActivityInput,
    ) -> StoredObject:
        operand = await materialize_context(input.operand)
        return InlineObject(data=eval_templated_object(input.obj, operand=operand))

    @activity.defn(name="get_error_handler_workflow_id_activity")
    async def _no_error_handler(*_args: object) -> None:
        return None

    wf_id = WorkflowUUID.new_uuid4()
    args = DSLRunArgs(
        role=_role(),
        wf_id=wf_id,
        dsl=_simple_dsl(),
        runtime_config=DSLConfig(environment="staging"),
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "test"},
            actions={"core.noop": "tracecat_registry"},
        ),
        time_anchor=datetime(2026, 1, 1, tzinfo=UTC),
        content_pack_alias="tc_inventory_crowdstrike",
    )

    task_queue = f"test-content-pack-gate-{uuid4()}"
    async with await WorkflowEnvironment.start_local(
        data_converter=get_data_converter(),
        dev_server_log_level="error",
    ) as env:
        async with (
            Worker(
                env.client,
                task_queue=task_queue,
                workflows=[DSLWorkflow],
                activities=[
                    _limits,
                    _availability,
                    _resolve_return,
                    _no_error_handler,
                    DSLActivities.compile_dsl_dependencies_activity,
                ],
                workflow_runner=new_sandbox_runner(),
            ),
            Worker(
                env.client,
                task_queue=config.TRACECAT__EXECUTOR_QUEUE,
                activities=[_execute_action],
            ),
        ):
            handle = await env.client.start_workflow(
                DSLWorkflow.run,
                args,
                id=generate_exec_id(wf_id),
                task_queue=task_queue,
                execution_timeout=timedelta(seconds=30),
            )
            with pytest.raises(WorkflowFailureError) as exc_info:
                await handle.result()
            history = await handle.fetch_history()
            patch_ids = await recorded_patch_ids(env.client, history)

    # Non-retryable: executed exactly once with resolved run environment, zero actions ran.
    assert len(availability_calls) == 1
    assert availability_calls[0].workflow_alias == "tc_inventory_crowdstrike"
    assert availability_calls[0].environment == "staging"
    assert action_calls == []
    assert isinstance(exc_info.value.cause, ApplicationError)
    assert exc_info.value.cause.non_retryable is True
    assert "CrowdStrike Falcon" in str(exc_info.value.cause)
    classification = extract_error_classification(exc_info.value.cause)
    assert classification is not None
    assert classification.kind == RuntimeErrorKind.WORKFLOW_CONTENT_PACK_UNAVAILABLE
    assert WorkflowPatch.CONTENT_PACK_AVAILABILITY_GATE.value in patch_ids
    # History replays cleanly on DSLWorkflow.
    await Replayer(
        workflows=[DSLWorkflow],
        data_converter=get_data_converter(),
        workflow_runner=new_sandbox_runner(),
    ).replay_workflow(history)


async def test_builtin_workflow_pull_path_runs_availability_gate_and_succeeds() -> None:
    availability_calls: list[CheckContentPackWorkflowAvailabilityInput] = []
    action_calls: list[str] = []

    @activity.defn(name="get_workflow_definition_activity")
    async def _get_definition(
        _input: GetWorkflowDefinitionActivityInputs,
    ) -> WorkflowDefinitionActivityResult:
        return WorkflowDefinitionActivityResult(
            dsl=_simple_dsl(),
            registry_lock=RegistryLock(
                origins={"tracecat_registry": "test"},
                actions={"core.noop": "tracecat_registry"},
            ),
            content_pack_alias="tc_inventory_crowdstrike",
        )

    @activity.defn(name="resolve_run_limits_activity")
    async def _limits(_org_id: OrganizationID) -> RunLimitsSnapshot:
        return RunLimitsSnapshot()

    @activity.defn(name="check_content_pack_workflow_availability_activity")
    async def _availability(
        input: CheckContentPackWorkflowAvailabilityInput,
    ) -> None:
        availability_calls.append(input)

    @activity.defn(name="execute_action_activity")
    async def _execute_action(input: RunActionInput, _role: Role) -> StoredObject:
        action_calls.append(input.task.ref)
        return InlineObject(data={"devices_synced": 3})

    @activity.defn(name="resolve_return_expression_activity")
    async def _resolve_return(
        input: EvaluateTemplatedObjectActivityInput,
    ) -> StoredObject:
        operand = await materialize_context(input.operand)
        return InlineObject(data=eval_templated_object(input.obj, operand=operand))

    @activity.defn(name="get_error_handler_workflow_id_activity")
    async def _no_error_handler(*_args: object) -> None:
        return None

    wf_id = WorkflowUUID.new_uuid4()
    # Pull path (as used by schedules): dsl=None, content_pack_alias comes from definition activity.
    args = DSLRunArgs(
        role=_role(),
        wf_id=wf_id,
        dsl=None,
        time_anchor=datetime(2026, 1, 1, tzinfo=UTC),
    )

    task_queue = f"test-content-pack-gate-{uuid4()}"
    async with await WorkflowEnvironment.start_local(
        data_converter=get_data_converter(),
        dev_server_log_level="error",
    ) as env:
        async with (
            Worker(
                env.client,
                task_queue=task_queue,
                workflows=[DSLWorkflow],
                activities=[
                    _get_definition,
                    _limits,
                    _availability,
                    _resolve_return,
                    _no_error_handler,
                    DSLActivities.compile_dsl_dependencies_activity,
                ],
                workflow_runner=new_sandbox_runner(),
            ),
            Worker(
                env.client,
                task_queue=config.TRACECAT__EXECUTOR_QUEUE,
                activities=[_execute_action],
            ),
        ):
            handle = await env.client.start_workflow(
                "DSLWorkflow",
                args,
                id=generate_exec_id(wf_id),
                task_queue=task_queue,
                execution_timeout=timedelta(seconds=30),
                result_type=InlineObject,
            )
            result = await handle.result()

    assert result == InlineObject(data={"devices_synced": 3})
    assert len(availability_calls) == 1
    assert availability_calls[0].workflow_alias == "tc_inventory_crowdstrike"
    assert availability_calls[0].environment == "default"
    assert action_calls == ["step_1"]


async def test_custom_workflow_pull_path_records_no_availability_patch_marker() -> None:
    """Pull-path custom workflow (e.g. scheduled) pays zero activities and no gate marker."""
    availability_calls: list[CheckContentPackWorkflowAvailabilityInput] = []
    action_calls: list[str] = []

    @activity.defn(name="get_workflow_definition_activity")
    async def _get_definition(
        _input: GetWorkflowDefinitionActivityInputs,
    ) -> WorkflowDefinitionActivityResult:
        return WorkflowDefinitionActivityResult(
            dsl=_simple_dsl(),
            registry_lock=RegistryLock(
                origins={"tracecat_registry": "test"},
                actions={"core.noop": "tracecat_registry"},
            ),
            content_pack_alias=None,
        )

    @activity.defn(name="resolve_run_limits_activity")
    async def _limits(_org_id: OrganizationID) -> RunLimitsSnapshot:
        return RunLimitsSnapshot()

    @activity.defn(name="check_content_pack_workflow_availability_activity")
    async def _availability(
        input: CheckContentPackWorkflowAvailabilityInput,
    ) -> None:
        availability_calls.append(input)

    @activity.defn(name="execute_action_activity")
    async def _execute_action(input: RunActionInput, _role: Role) -> StoredObject:
        action_calls.append(input.task.ref)
        return InlineObject(data={"custom": True})

    @activity.defn(name="resolve_return_expression_activity")
    async def _resolve_return(
        input: EvaluateTemplatedObjectActivityInput,
    ) -> StoredObject:
        operand = await materialize_context(input.operand)
        return InlineObject(data=eval_templated_object(input.obj, operand=operand))

    @activity.defn(name="get_error_handler_workflow_id_activity")
    async def _no_error_handler(*_args: object) -> None:
        return None

    wf_id = WorkflowUUID.new_uuid4()
    args = DSLRunArgs(
        role=_role(),
        wf_id=wf_id,
        dsl=None,
        time_anchor=datetime(2026, 1, 1, tzinfo=UTC),
    )

    task_queue = f"test-content-pack-pull-custom-{uuid4()}"
    async with await WorkflowEnvironment.start_local(
        data_converter=get_data_converter(),
        dev_server_log_level="error",
    ) as env:
        async with (
            Worker(
                env.client,
                task_queue=task_queue,
                workflows=[DSLWorkflow],
                activities=[
                    _get_definition,
                    _limits,
                    _availability,
                    _resolve_return,
                    _no_error_handler,
                    DSLActivities.compile_dsl_dependencies_activity,
                ],
                workflow_runner=new_sandbox_runner(),
            ),
            Worker(
                env.client,
                task_queue=config.TRACECAT__EXECUTOR_QUEUE,
                activities=[_execute_action],
            ),
        ):
            handle = await env.client.start_workflow(
                "DSLWorkflow",
                args,
                id=generate_exec_id(wf_id),
                task_queue=task_queue,
                execution_timeout=timedelta(seconds=30),
                result_type=InlineObject,
            )
            result = await handle.result()
            history = await handle.fetch_history()
            patch_ids = await recorded_patch_ids(env.client, history)

    assert result == InlineObject(data={"custom": True})
    assert availability_calls == []
    assert action_calls == ["step_1"]
    assert WorkflowPatch.CONTENT_PACK_AVAILABILITY_GATE.value not in patch_ids


@workflow.defn(name="DSLWorkflow", sandboxed=False)
class _PreGateDSLWorkflow(DSLWorkflow):
    """Records a pre-patch history where the gate patch did not exist."""

    @workflow.run
    async def run(self, args: DSLRunArgs) -> StoredObject:
        # Simulate a history recorded before WorkflowPatch.CONTENT_PACK_AVAILABILITY_GATE:
        # content_pack_alias is carried in args, yet no patch marker or gate activity runs.
        orig_patched = workflow.patched

        def _pre_gate_patched(patch_id: str) -> bool:
            if patch_id == WorkflowPatch.CONTENT_PACK_AVAILABILITY_GATE:
                return False
            return orig_patched(patch_id)

        workflow.patched = _pre_gate_patched  # type: ignore[assignment]
        try:
            return await super().run(args)
        finally:
            workflow.patched = orig_patched  # type: ignore[assignment]


async def test_pre_gate_history_with_alias_replays_cleanly_on_current_dsl_workflow() -> (
    None
):
    """A history recorded with content_pack_alias set and no gate marker replays cleanly."""

    @activity.defn(name="resolve_run_limits_activity")
    async def _limits(_org_id: OrganizationID) -> RunLimitsSnapshot:
        return RunLimitsSnapshot()

    @activity.defn(name="execute_action_activity")
    async def _execute_action(_input: RunActionInput, _role: Role) -> StoredObject:
        return InlineObject(data={"replayed": True})

    @activity.defn(name="resolve_return_expression_activity")
    async def _resolve_return(
        input: EvaluateTemplatedObjectActivityInput,
    ) -> StoredObject:
        operand = await materialize_context(input.operand)
        return InlineObject(data=eval_templated_object(input.obj, operand=operand))

    @activity.defn(name="get_error_handler_workflow_id_activity")
    async def _no_error_handler(*_args: object) -> None:
        return None

    wf_id = WorkflowUUID.new_uuid4()
    args = DSLRunArgs(
        role=_role(),
        wf_id=wf_id,
        dsl=_simple_dsl(),
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "test"},
            actions={"core.noop": "tracecat_registry"},
        ),
        time_anchor=datetime(2026, 1, 1, tzinfo=UTC),
        content_pack_alias="tc_inventory_crowdstrike",
    )

    task_queue = f"test-content-pack-pre-gate-{uuid4()}"
    async with await WorkflowEnvironment.start_local(
        data_converter=get_data_converter(),
        dev_server_log_level="error",
    ) as env:
        async with (
            Worker(
                env.client,
                task_queue=task_queue,
                workflows=[_PreGateDSLWorkflow],
                activities=[
                    _limits,
                    _resolve_return,
                    _no_error_handler,
                    DSLActivities.compile_dsl_dependencies_activity,
                ],
                workflow_runner=new_sandbox_runner(),
            ),
            Worker(
                env.client,
                task_queue=config.TRACECAT__EXECUTOR_QUEUE,
                activities=[_execute_action],
            ),
        ):
            handle = await env.client.start_workflow(
                "DSLWorkflow",
                args,
                id=generate_exec_id(wf_id),
                task_queue=task_queue,
                execution_timeout=timedelta(seconds=30),
                result_type=InlineObject,
            )
            result = await handle.result()
            history = await handle.fetch_history()
            patch_ids = await recorded_patch_ids(env.client, history)

    assert result == InlineObject(data={"replayed": True})
    assert WorkflowPatch.CONTENT_PACK_AVAILABILITY_GATE.value not in patch_ids

    # Current DSLWorkflow (with WorkflowPatch.CONTENT_PACK_AVAILABILITY_GATE enabled)
    # must replay the marker-free history without non-determinism errors.
    await Replayer(
        workflows=[DSLWorkflow],
        data_converter=get_data_converter(),
        workflow_runner=new_sandbox_runner(),
    ).replay_workflow(history)
