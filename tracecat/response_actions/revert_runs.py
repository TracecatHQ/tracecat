"""Start the run that reverts a run of a response action."""

from __future__ import annotations

import datetime
import uuid
from typing import Any

from temporalio.client import WorkflowExecutionStatus

from tracecat.db.models import ResponseActionRevert
from tracecat.exceptions import (
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.response_actions.calls import (
    AGENT_PROMPT_ARG,
    build_revert_action_call,
    build_revert_inputs,
    reads_run_result,
)
from tracecat.response_actions.enums import (
    ResponseActionCallKind,
    ResponseActionErrorCode,
)
from tracecat.response_actions.service import ResponseActionsService, call_of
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


def _case_id_of(inputs: Any) -> uuid.UUID | None:
    """The case a run started from a case task was for."""
    match inputs:
        case {"case_id": str(case_id)}:
            try:
                return uuid.UUID(case_id)
            except ValueError:
                return None
        case _:
            return None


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
    revert = await service.get_revert(wf_exec_id, run_id)
    if revert is None:
        return None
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
    """Revert a completed run of a response action by running its revert.

    A revert workflow starts with the revert args evaluated against the run, or
    with the run's inputs when there are none. A revert action is called with
    the revert args. A run started from a case task is reverted on that task.

    Raises:
        TracecatNotFoundError: If the run is not a visible run of a response
            action.
        TracecatValidationError: If the response action has no revert, the run
            did not complete or is itself a revert or a check, or it lacks
            what the revert args read.
        TracecatConflictError: If the run is already reverted or being reverted.
    """
    response_action = await service.response_action_of_run(wf_exec_id)
    revert_target = call_of(response_action, ResponseActionCallKind.REVERT)
    if not revert_target.is_set:
        raise TracecatValidationError("The response action has no revert")
    try:
        execution = await executions.require_execution(wf_exec_id)
    except WorkflowExecutionNotFoundError as e:
        raise TracecatNotFoundError("Run not found") from e
    state = (await service.revert_states({(wf_exec_id, execution.run_id)}))[
        wf_exec_id, execution.run_id
    ]
    if state.reverts is not None or state.is_check:
        raise TracecatValidationError("A revert or a check cannot be reverted")
    revert_args = revert_target.args
    if revert_target.agent_preset_id is not None:
        # An agent's prompt is evaluated the way an action's arguments are
        if revert_target.prompt is None:
            raise TracecatValidationError("The revert agent has no prompt")
        revert_args = {AGENT_PROMPT_ARG: revert_target.prompt}
    try:
        inputs, result = await executions.get_run_inputs_and_result(
            wf_exec_id, with_result=reads_run_result(revert_args)
        )
    except WorkflowExecutionNotFoundError as e:
        raise TracecatNotFoundError("Run not found") from e
    except ValueError as e:
        raise TracecatValidationError(str(e)) from e
    correlation_id = execution.typed_search_attributes.get(
        TemporalSearchAttr.CORRELATION_ID.key
    )
    on_case_task = correlation_id is not None and correlation_id.startswith(
        f"{CASE_TASK_CORRELATION_KIND}:"
    )
    action_args: dict[str, Any] | None = None
    payload: Any
    if revert_target.runs_as_action:
        action_args, payload = build_revert_action_call(
            revert_args, inputs=inputs, result=result
        )
    else:
        payload = build_revert_inputs(revert_args, inputs=inputs, result=result)
        if on_case_task and isinstance(inputs, dict) and isinstance(payload, dict):
            # The revert runs on the same case task as the run it reverts
            payload = {
                **payload,
                **{key: inputs[key] for key in ("case_id", "task_id") if key in inputs},
            }
    revert = await service.claim_revert(
        wf_exec_id,
        execution.run_id,
        replace=await _replaceable_revert(
            service, executions, wf_exec_id, execution.run_id
        ),
    )
    try:
        if revert_target.agent_preset_id is not None:
            assert action_args is not None
            target = await service.build_call_target(
                response_action,
                ResponseActionCallKind.REVERT,
                prompt=action_args[AGENT_PROMPT_ARG],
                case_id=_case_id_of(inputs) if on_case_task else None,
            )
        else:
            target = await service.build_call_target(
                response_action, ResponseActionCallKind.REVERT, action_args=action_args
            )
        async with service.starting(target):
            response = executions.create_workflow_execution_nowait(
                dsl=target.dsl,
                wf_id=target.wf_id,
                payload=payload,
                registry_lock=target.registry_lock,
                correlation_id=correlation_id,
                on_start_failed=service.background_start_cleanup(target),
            )
    except Exception:
        await service.session.delete(revert)
        await service.session.commit()
        raise
    revert.revert_wf_exec_id = response["wf_exec_id"]
    await service.session.commit()
    await service.record_agent_run(target, response["wf_exec_id"])
    if target.agent_session_id is not None:
        response["agent_session_id"] = target.agent_session_id
    return response
