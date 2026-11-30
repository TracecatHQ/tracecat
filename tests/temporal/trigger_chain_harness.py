"""Run a parent DSL workflow with an action and a waiting child workflow.

Used by ``test_trigger_chain_workflow.py`` to see what run context each action
gets, and to record the histories it replays. This module imports nothing the
trigger chain change added, so the same code recorded the fixture histories
on the base commit (see ``fixtures/trigger_chain/README.md``).
"""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

from temporalio import activity
from temporalio.api.enums.v1 import EventType
from temporalio.client import Client, WorkflowHandle
from temporalio.worker import Worker

from tracecat import config
from tracecat.auth.types import Role
from tracecat.dsl.action import DSLActivities, PrepareSubflowActivityInput
from tracecat.dsl.common import (
    DSLEntrypoint,
    DSLInput,
    DSLRunArgs,
    PreparedSubflowResult,
)
from tracecat.dsl.enums import PlatformAction, WaitStrategy
from tracecat.dsl.init_activities import (
    RunLimitsSnapshot,
    resolve_run_limits_activity,
    resolve_workflow_concurrency_limits_enabled_activity,
)
from tracecat.dsl.interceptor import RuntimeErrorAttributionInterceptor
from tracecat.dsl.schemas import ActionStatement, RunActionInput
from tracecat.dsl.worker import new_sandbox_runner
from tracecat.dsl.workflow import DSLWorkflow
from tracecat.identifiers import OrganizationID
from tracecat.identifiers.workflow import WorkflowUUID, generate_exec_id
from tracecat.registry.lock.types import RegistryLock
from tracecat.storage.object import InlineObject, StoredObject

CHILD_WF_ID = WorkflowUUID.new("wf-00000000000000000000000000000c41")
LOCK = RegistryLock(
    origins={"tracecat_registry": "test"},
    actions={"core.transform.reshape": "tracecat_registry"},
)

SEEN: list[tuple[str, dict[str, Any]]] = []
"""Each action's ref and the run context it got, in the order they ran."""


def _activity_name(activity_def: object) -> str:
    """Read the name Temporal attaches dynamically to an activity definition."""
    return getattr(activity_def, "__temporal_activity_definition").name


@activity.defn(
    name=_activity_name(resolve_workflow_concurrency_limits_enabled_activity)
)
async def _limits_off() -> bool:
    return False


@activity.defn(name=_activity_name(resolve_run_limits_activity))
async def _unlimited(_org_id: OrganizationID) -> RunLimitsSnapshot:
    return RunLimitsSnapshot()


@activity.defn(name="execute_action_activity")
async def _record_action(input: RunActionInput, _role: Role) -> StoredObject:
    SEEN.append((input.task.ref, input.run_context.model_dump(mode="json")))
    return InlineObject(data=input.task.ref)


def _reshape(ref: str, depends_on: list[str] | None = None) -> ActionStatement:
    return ActionStatement(
        ref=ref,
        action="core.transform.reshape",
        args={"value": ref},
        depends_on=depends_on or [],
    )


def child_dsl() -> DSLInput:
    return DSLInput(
        title="Chain child",
        description="Second-level run",
        entrypoint=DSLEntrypoint(ref="child_action"),
        actions=[_reshape("child_action")],
    )


@activity.defn(name=_activity_name(DSLActivities.prepare_subflow_activity))
async def _prepare_child(_input: PrepareSubflowActivityInput) -> PreparedSubflowResult:
    return PreparedSubflowResult(wf_id=CHILD_WF_ID, dsl=child_dsl(), registry_lock=LOCK)


def parent_run_args(**extra: Any) -> DSLRunArgs:
    """A parent run: one action, then a waiting child run with one action."""
    return DSLRunArgs(
        role=Role(
            type="service",
            service_id="tracecat-runner",
            workspace_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
        ),
        wf_id=WorkflowUUID.new_uuid4(),
        dsl=DSLInput(
            title="Chain parent",
            description="Run started by a trigger",
            entrypoint=DSLEntrypoint(ref="parent_action"),
            actions=[
                _reshape("parent_action"),
                ActionStatement(
                    ref="call_child",
                    action=PlatformAction.CHILD_WORKFLOW_EXECUTE,
                    args={
                        "workflow_id": CHILD_WF_ID.short(),
                        "trigger_inputs": {"from": "parent"},
                        "wait_strategy": WaitStrategy.WAIT.value,
                    },
                    depends_on=["parent_action"],
                ),
            ],
        ),
        trigger_inputs=InlineObject(data={"source": "trigger-chain-test"}),
        registry_lock=LOCK,
        time_anchor=datetime(2026, 1, 1, tzinfo=UTC),
        **extra,
    )


async def run_parent(
    client: Client, run_args: DSLRunArgs
) -> tuple[WorkflowHandle[Any, Any], WorkflowHandle[Any, Any]]:
    """Run the parent to completion; return its handle and the child's."""
    task_queue = f"trigger-chain-{uuid.uuid4()}"
    with ThreadPoolExecutor(max_workers=4) as threads:
        return await _run_parent(client, run_args, task_queue, threads)


async def _run_parent(
    client: Client,
    run_args: DSLRunArgs,
    task_queue: str,
    threads: ThreadPoolExecutor,
) -> tuple[WorkflowHandle[Any, Any], WorkflowHandle[Any, Any]]:
    async with (
        Worker(
            client=client,
            task_queue=task_queue,
            activities=[
                _limits_off,
                _unlimited,
                _prepare_child,
                DSLActivities.compile_dsl_dependencies_activity,
                DSLActivities.evaluate_templated_object_activity,
            ],
            workflows=[DSLWorkflow],
            workflow_runner=new_sandbox_runner(),
            interceptors=[RuntimeErrorAttributionInterceptor()],
            activity_executor=threads,
        ),
        Worker(
            client=client,
            task_queue=config.TRACECAT__EXECUTOR_QUEUE,
            activities=[_record_action],
        ),
    ):
        handle = await client.start_workflow(
            DSLWorkflow.run,
            run_args,
            id=generate_exec_id(run_args.wf_id),
            task_queue=task_queue,
            execution_timeout=timedelta(seconds=60),
        )
        await handle.result()
    history = await handle.fetch_history()
    (child_id,) = [
        event.child_workflow_execution_started_event_attributes.workflow_execution.workflow_id
        for event in history.events
        if event.event_type == EventType.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_STARTED
    ]
    return handle, client.get_workflow_handle(child_id)
