"""Start the run that reverts a run of a response action."""

from __future__ import annotations

import datetime

from temporalio.client import WorkflowExecutionStatus

from tracecat.db.models import ResponseActionRevert
from tracecat.exceptions import (
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.response_actions.enums import (
    ResponseActionErrorCode,
    ResponseActionKind,
)
from tracecat.response_actions.revert import build_revert_inputs, reads_run_result
from tracecat.response_actions.service import ResponseActionsService
from tracecat.workflow.executions.correlation import CASE_TASK_CORRELATION_KIND
from tracecat.workflow.executions.enums import TemporalSearchAttr
from tracecat.workflow.executions.schemas import WorkflowExecutionCreateResponse
from tracecat.workflow.executions.service import (
    WorkflowExecutionNotFoundError,
    WorkflowExecutionsService,
)

_REVERT_START_TIMEOUT = datetime.timedelta(minutes=1)
"""How long a revert may take to start before another may replace it."""

_UNSUCCESSFUL_STATUSES = frozenset(
    {
        WorkflowExecutionStatus.FAILED,
        WorkflowExecutionStatus.CANCELED,
        WorkflowExecutionStatus.TERMINATED,
        WorkflowExecutionStatus.TIMED_OUT,
    }
)


async def revert_run_failed(
    executions: WorkflowExecutionsService,
    revert_wf_exec_id: str | None,
    started_at: datetime.datetime,
) -> bool:
    """Whether a revert ended unsuccessfully or never started, so a new one may start.

    A revert with no run yet is given time to start before it counts as failed.
    """
    revert_run = (
        await executions.get_execution(revert_wf_exec_id)
        if revert_wf_exec_id is not None
        else None
    )
    if revert_run is None:
        age = datetime.datetime.now(datetime.UTC) - started_at
        return age > _REVERT_START_TIMEOUT
    return revert_run.status in _UNSUCCESSFUL_STATUSES


async def _replaceable_revert(
    service: ResponseActionsService,
    executions: WorkflowExecutionsService,
    wf_exec_id: str,
    run_id: str,
) -> ResponseActionRevert | None:
    """An earlier revert of the run that a new one may replace.

    Raises:
        TracecatConflictError: If the run has a revert that is starting,
            running or succeeded.
    """
    revert = await service.get_revert(wf_exec_id)
    if revert is None:
        return None
    if revert.run_id != run_id:
        # The run was reset since: the earlier revert is not of this run
        return revert
    if not await revert_run_failed(
        executions, revert.revert_wf_exec_id, revert.updated_at
    ):
        raise TracecatConflictError(
            "The run is already reverted or being reverted",
            detail={"code": ResponseActionErrorCode.ALREADY_REVERTED.value},
        )
    return revert


async def start_revert_run(
    service: ResponseActionsService,
    executions: WorkflowExecutionsService,
    wf_exec_id: str,
) -> WorkflowExecutionCreateResponse:
    """Revert a completed run of a response action by running its revert action.

    The revert starts with the response action's revert args evaluated against
    the run, or with the run's inputs when it has none. A run started from a
    case task is reverted on that task.

    Raises:
        TracecatNotFoundError: If the run is not a visible run of a response
            action.
        TracecatValidationError: If the response action has no revert action,
            the run did not complete, or it lacks what the revert args read.
        TracecatConflictError: If the run is already reverted or being reverted.
    """
    response_action = await service.response_action_of_run(wf_exec_id)
    if response_action.revert_action_id is None:
        raise TracecatValidationError("The response action has no revert action")
    revert_action = await service.get_response_action(response_action.revert_action_id)
    try:
        execution = await executions.require_execution(wf_exec_id)
        inputs, result = await executions.get_run_inputs_and_result(
            wf_exec_id, with_result=reads_run_result(response_action.revert_args)
        )
    except WorkflowExecutionNotFoundError as e:
        raise TracecatNotFoundError("Run not found") from e
    except ValueError as e:
        raise TracecatValidationError(str(e)) from e
    payload = build_revert_inputs(
        response_action.revert_args, inputs=inputs, result=result
    )
    # A workflow's saved args are the base of its trigger payload
    if (
        revert_action.kind == ResponseActionKind.WORKFLOW.value
        and (base := dict(revert_action.args or {}))
        and (payload is None or isinstance(payload, dict))
    ):
        payload = {**base, **(payload or {})}
    correlation_id = execution.typed_search_attributes.get(
        TemporalSearchAttr.CORRELATION_ID.key
    )
    if (
        correlation_id is not None
        and correlation_id.startswith(f"{CASE_TASK_CORRELATION_KIND}:")
        and isinstance(inputs, dict)
        and isinstance(payload, dict)
    ):
        # The revert runs on the same case task as the run it reverts
        payload = {
            **payload,
            **{key: inputs[key] for key in ("case_id", "task_id") if key in inputs},
        }
    target = await service.build_run_target(revert_action)
    revert = await service.claim_revert(
        wf_exec_id,
        execution.run_id,
        replace=await _replaceable_revert(
            service, executions, wf_exec_id, execution.run_id
        ),
    )
    try:
        response = executions.create_workflow_execution_nowait(
            dsl=target.dsl,
            wf_id=target.wf_id,
            payload=payload,
            registry_lock=target.registry_lock,
            correlation_id=correlation_id,
        )
    except Exception:
        await service.session.delete(revert)
        await service.session.commit()
        raise
    revert.revert_wf_exec_id = response["wf_exec_id"]
    await service.session.commit()
    return response
