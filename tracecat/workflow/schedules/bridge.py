import asyncio
import uuid
from datetime import datetime, timedelta
from typing import Any, Literal

import temporalio.client
from temporalio.api.common.v1 import Payloads
from temporalio.api.workflowservice.v1 import (
    DescribeScheduleRequest,
    UpdateScheduleRequest,
)
from temporalio.common import Priority, TypedSearchAttributes
from temporalio.exceptions import TemporalError
from temporalio.service import RPCError, RPCStatusCode

from tracecat import config
from tracecat.auth.types import Role
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.dsl.client import get_temporal_client
from tracecat.dsl.common import DSLRunArgs
from tracecat.identifiers import ScheduleUUID, WorkflowID
from tracecat.identifiers.schedules import AnyScheduleID
from tracecat.logger import logger
from tracecat.temporal.fairness import org_priority
from tracecat.workflow.executions.enums import (
    ExecutionType,
    TemporalSearchAttr,
    TriggerType,
)
from tracecat.workflow.schedules.schemas import ScheduleTriggerArgs, ScheduleUpdate

STARTER_EXECUTION_TIMEOUT = timedelta(hours=4)
"""How long a starter run may last. It outlasts every retry of its activity
(about 2 h 45 min at worst), and ends a run left waiting for a worker that
does not know its type."""


def build_schedule_search_attributes(role: Role) -> TypedSearchAttributes:
    """Build search attributes for scheduled workflows."""
    pairs = [
        TriggerType.SCHEDULED.to_temporal_search_attr_pair(),
        ExecutionType.PUBLISHED.to_temporal_search_attr_pair(),
    ]
    if role.workspace_id is not None:
        pairs.append(
            TemporalSearchAttr.WORKSPACE_ID.create_pair(str(role.workspace_id))
        )
    return TypedSearchAttributes(search_attributes=pairs)


async def _get_handle(schedule_id: AnyScheduleID) -> temporalio.client.ScheduleHandle:
    schedule_uuid = ScheduleUUID.new(schedule_id)
    client = await get_temporal_client()
    temporal_id = schedule_uuid.to_legacy()
    return client.get_schedule_handle(temporal_id)


SCHEDULE_TRIGGER_WORKFLOW = "ScheduleTriggerWorkflow"
"""The workflow type a schedule's action starts once it has targets other than
its own workflow (``tracecat.workflow.schedules.starter``)."""


def _temporal_ids(schedule_id: AnyScheduleID) -> tuple[ScheduleUUID, str]:
    schedule_uuid = ScheduleUUID.new(schedule_id)
    return schedule_uuid, schedule_uuid.to_legacy()


def _workflow_action(
    workflow_id: WorkflowID,
    schedule_id: AnyScheduleID,
    role: Role,
    *,
    timeout: float | None,
    priority: Priority | None = None,
) -> temporalio.client.ScheduleActionStartWorkflow:
    """The action that starts the schedule's own workflow directly."""
    # Importing here to avoid circular imports...
    from tracecat.dsl.workflow import DSLWorkflow

    schedule_kwargs: dict[str, Any] = {}
    if timeout:
        schedule_kwargs["execution_timeout"] = timedelta(seconds=timeout)
    if task_timeout := config.TEMPORAL__TASK_TIMEOUT:
        schedule_kwargs["task_timeout"] = timedelta(seconds=float(task_timeout))

    schedule_uuid, temporal_schedule_id = _temporal_ids(schedule_id)
    workflow_schedule_id = f"{workflow_id.short()}/{temporal_schedule_id}"
    return temporalio.client.ScheduleActionStartWorkflow(
        DSLWorkflow.run,
        # Scheduled workflow only needs to know the workflow ID
        # and the role of the user who scheduled it. Everything else
        # is pulled inside the workflow itself.
        # Pass the native ScheduleUUID (UUID) - it will be serialized as UUID string
        DSLRunArgs(role=role, wf_id=workflow_id, schedule_id=schedule_uuid),
        id=workflow_schedule_id,
        task_queue=config.TEMPORAL__CLUSTER_QUEUE,
        typed_search_attributes=build_schedule_search_attributes(role),
        priority=org_priority(role.organization_id, priority or Priority.default),
        **schedule_kwargs,
    )


def _starter_action(
    schedule_id: AnyScheduleID, role: Role, *, priority: Priority | None = None
) -> temporalio.client.ScheduleActionStartWorkflow:
    """The action that starts every bound target through the starter workflow.

    Its run carries no Tracecat search attributes, so run lists never show
    it; the runs it starts carry the schedule's trigger ID instead.
    """
    schedule_uuid, temporal_schedule_id = _temporal_ids(schedule_id)
    return temporalio.client.ScheduleActionStartWorkflow(
        SCHEDULE_TRIGGER_WORKFLOW,
        ScheduleTriggerArgs(role=role, schedule_id=schedule_uuid),
        id=f"schedule-trigger/{temporal_schedule_id}",
        task_queue=config.TRACECAT__BACKGROUND_QUEUE,
        execution_timeout=STARTER_EXECUTION_TIMEOUT,
        priority=org_priority(role.organization_id, priority or Priority.default),
    )


def is_starter_action(action: temporalio.client.ScheduleAction) -> bool:
    """Whether a schedule's action starts the starter workflow."""
    return (
        isinstance(action, temporalio.client.ScheduleActionStartWorkflow)
        and action.workflow == SCHEDULE_TRIGGER_WORKFLOW
    )


async def _action_role(action: temporalio.client.ScheduleActionStartWorkflow) -> Role:
    """The role a schedule's runs start with, read from its action's argument."""
    from tracecat.workflow.executions.common import extract_first

    try:
        raw_args = await extract_first(Payloads(payloads=[action.args[0]]))
        if is_starter_action(action):
            return ScheduleTriggerArgs.model_validate(raw_args).role
        return DSLRunArgs.model_validate(raw_args).role
    except Exception as e:
        logger.warning(
            "Error extracting role from schedule action",
            error=e,
        )
        return Role(
            type="service",
            service_id="tracecat-schedule-runner",
            scopes=SERVICE_PRINCIPAL_SCOPES["tracecat-schedule-runner"],
        )


async def create_schedule(
    workflow_id: WorkflowID,
    schedule_id: AnyScheduleID,
    role: Role,
    *,
    cron: str | None = None,
    every: timedelta | None = None,
    offset: timedelta | None = None,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
    timeout: float | None = None,
    status: Literal["online", "offline"] = "online",
) -> temporalio.client.ScheduleHandle:
    client = await get_temporal_client()

    _, temporal_schedule_id = _temporal_ids(schedule_id)

    if (cron is None or not cron.strip()) and every is None:
        raise ValueError("Either cron or every must be provided for a schedule")

    spec_kwargs: dict[str, Any] = {
        "start_at": start_at,
        "end_at": end_at,
    }
    if cron and cron.strip():
        spec_kwargs["cron_expressions"] = [cron]
    elif every is not None:
        spec_kwargs["intervals"] = [
            temporalio.client.ScheduleIntervalSpec(every=every, offset=offset)
        ]

    return await client.create_schedule(
        id=temporal_schedule_id,
        schedule=temporalio.client.Schedule(
            action=_workflow_action(workflow_id, schedule_id, role, timeout=timeout),
            spec=temporalio.client.ScheduleSpec(**spec_kwargs),
            policy=temporalio.client.SchedulePolicy(
                # Allow overlapping workflows to run in parallel
                overlap=temporalio.client.ScheduleOverlapPolicy.ALLOW_ALL,
            ),
            state=temporalio.client.ScheduleState(paused=status != "online"),
        ),
    )


async def use_starter_action(schedule_id: AnyScheduleID) -> None:
    """Point the schedule's action at the starter workflow, if it isn't yet.

    Changes later fires only; runs already started are untouched. The spec,
    policy and paused state stay as they are.
    """

    async def _update(
        input: temporalio.client.ScheduleUpdateInput,
    ) -> temporalio.client.ScheduleUpdate | None:
        schedule = input.description.schedule
        action = schedule.action
        if not isinstance(action, temporalio.client.ScheduleActionStartWorkflow):
            raise NotImplementedError(
                "Only ScheduleActionStartWorkflow is supported for now."
            )
        if is_starter_action(action):
            return None
        schedule.action = _starter_action(
            schedule_id, await _action_role(action), priority=action.priority
        )
        return temporalio.client.ScheduleUpdate(schedule=schedule)

    handle = await _get_handle(schedule_id)
    await handle.update(_update)


async def use_workflow_action(
    schedule_id: AnyScheduleID, workflow_id: WorkflowID, *, timeout: float | None
) -> None:
    """Point the schedule's action back at its own workflow, if it isn't yet.

    The action is rebuilt exactly as ``create_schedule`` builds it, from the
    schedule row's workflow and timeout.
    """

    async def _update(
        input: temporalio.client.ScheduleUpdateInput,
    ) -> temporalio.client.ScheduleUpdate | None:
        schedule = input.description.schedule
        action = schedule.action
        if not is_starter_action(action):
            return None
        if not isinstance(action, temporalio.client.ScheduleActionStartWorkflow):
            raise NotImplementedError(
                "Only ScheduleActionStartWorkflow is supported for now."
            )
        schedule.action = _workflow_action(
            workflow_id,
            schedule_id,
            await _action_role(action),
            timeout=timeout,
            priority=action.priority,
        )
        return temporalio.client.ScheduleUpdate(schedule=schedule)

    handle = await _get_handle(schedule_id)
    await handle.update(_update)


_ROLE_UPDATE_ATTEMPTS = 3
_ROLE_RETRY_DELAY_SECONDS = 0.25


async def update_schedule_role(schedule_id: AnyScheduleID, role: Role) -> None:
    """Refresh the role embedded in a Temporal schedule's action without changing
    its spec, paused state, timeout, or inputs.

    Uses ``describe_schedule`` + ``update_schedule`` with Temporal's
    ``conflict_token`` (retrying on ``FAILED_PRECONDITION`` or silent drop) so a
    concurrent pause, unpause, or edit landing between read and write is never
    reverted.
    """
    from tracecat.workflow.executions.common import extract_first

    client = await get_temporal_client()
    temporal_id = ScheduleUUID.new(schedule_id).to_legacy()
    sent_update = False

    for attempt in range(_ROLE_UPDATE_ATTEMPTS + 1):
        if sent_update:
            await asyncio.sleep(_ROLE_RETRY_DELAY_SECONDS)
        described = await client.workflow_service.describe_schedule(
            DescribeScheduleRequest(
                namespace=client.namespace, schedule_id=temporal_id
            ),
            retry=True,
        )
        schedule = described.schedule
        if not schedule.action.HasField("start_workflow"):
            raise NotImplementedError(
                "Only start_workflow schedule actions are supported for now."
            )
        start = schedule.action.start_workflow
        raw_args = await extract_first(start.input)
        if start.workflow_type.name == SCHEDULE_TRIGGER_WORKFLOW:
            trigger_args = ScheduleTriggerArgs.model_validate(raw_args)
            if trigger_args.role == role:
                return
            updated_arg: ScheduleTriggerArgs | DSLRunArgs = trigger_args.model_copy(
                update={"role": role}
            )
        else:
            run_args = DSLRunArgs.model_validate(raw_args)
            if run_args.role == role:
                return
            updated_arg = run_args.model_copy(update={"role": role})

        if attempt == _ROLE_UPDATE_ATTEMPTS:
            break

        encoded = await client.data_converter.encode([updated_arg])
        start.input.ClearField("payloads")
        start.input.payloads.extend(encoded)

        # A pause, unpause, or edit after describe makes the conflict token
        # stale; Temporal then drops the write or returns FAILED_PRECONDITION,
        # so the concurrent change is never overwritten. The next describe
        # confirms whether our role landed or retries against the fresh state.
        try:
            await client.workflow_service.update_schedule(
                UpdateScheduleRequest(
                    namespace=client.namespace,
                    schedule_id=temporal_id,
                    schedule=schedule,
                    conflict_token=described.conflict_token,
                    identity=client.identity,
                    request_id=str(uuid.uuid4()),
                ),
                retry=True,
            )
        except RPCError as exc:
            if exc.status != RPCStatusCode.FAILED_PRECONDITION:
                raise
        sent_update = True

    raise RuntimeError(
        f"Temporal schedule {temporal_id} kept changing during role refresh"
    )


async def delete_schedule(schedule_id: AnyScheduleID) -> None:
    schedule_uuid = ScheduleUUID.new(schedule_id)
    handle = await _get_handle(schedule_uuid)
    try:
        await handle.delete()
    except TemporalError as e:
        msg = str(e).lower()
        # Check for schedule-specific not found conditions
        if any(
            phrase in msg
            for phrase in ["schedule not found", "not found", "does not exist"]
        ):
            logger.warning(
                f"Temporal schedule {schedule_uuid.to_legacy()} not found, skipping deletion"
            )
            return None
        if "workflow execution already completed" not in msg:
            raise RuntimeError(f"Error deleting schedule: {e}") from e
    return None


async def update_schedule(schedule_id: AnyScheduleID, params: ScheduleUpdate) -> None:
    async def _update_schedule(
        input: temporalio.client.ScheduleUpdateInput,
    ) -> temporalio.client.ScheduleUpdate:
        set_fields = params.model_dump(exclude_unset=True)
        action = input.description.schedule.action
        spec = input.description.schedule.spec
        state = input.description.schedule.state

        if "status" in set_fields:
            state.paused = set_fields["status"] != "online"
        if not isinstance(action, temporalio.client.ScheduleActionStartWorkflow):
            raise NotImplementedError(
                "Only ScheduleActionStartWorkflow is supported for now."
            )
        # Extract role from existing schedule to rebuild search attributes
        role = await _action_role(action)
        # Rewriting the whole action must not drop the org's fairness key,
        # including one the fairness backfill set after this read.
        action.priority = org_priority(role.organization_id, action.priority)
        # The starter reads inputs and timeout from the schedule row when it
        # fires, and its own run carries no search attributes.
        if not is_starter_action(action):
            action.typed_search_attributes = build_schedule_search_attributes(role)
            if "inputs" in set_fields:
                action.args[0].dsl.trigger_inputs = set_fields["inputs"]  # type: ignore
            if "timeout" in set_fields:
                timeout = set_fields["timeout"]
                action.execution_timeout = (
                    timedelta(seconds=timeout) if timeout else None
                )
        # We only support one interval per schedule for now
        cron_enabled = False
        if "cron" in set_fields:
            cron = set_fields["cron"]
            if cron:
                spec.cron_expressions = [cron]
                # Prefer cron schedules over intervals when explicitly provided
                spec.intervals = []
                cron_enabled = True
            else:
                spec.cron_expressions = []

        # Determine interval configuration if requested
        if not cron_enabled and ("every" in set_fields or "offset" in set_fields):
            current_interval = spec.intervals[0] if spec.intervals else None
            every = set_fields.get("every", getattr(current_interval, "every", None))
            offset = set_fields.get("offset", getattr(current_interval, "offset", None))

            if every is None:
                spec.intervals = []
            else:
                spec.intervals = [
                    temporalio.client.ScheduleIntervalSpec(every=every, offset=offset)
                ]
                # Clear cron expressions when switching to interval-based scheduling
                # to prevent double-triggering
                spec.cron_expressions = []
        if "start_at" in set_fields:
            spec.start_at = set_fields["start_at"]
        if "end_at" in set_fields:
            spec.end_at = set_fields["end_at"]

        return temporalio.client.ScheduleUpdate(schedule=input.description.schedule)

    handle = await _get_handle(schedule_id)
    return await handle.update(_update_schedule)
