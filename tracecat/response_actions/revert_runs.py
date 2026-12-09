"""Start the run that reverts a run of a response action."""

from __future__ import annotations

import datetime
from typing import Any

from temporalio.client import WorkflowExecutionStatus

from tracecat.cases.event_schemas import ResponseRevertEvent
from tracecat.db.models import ResponseActionRevert
from tracecat.exceptions import (
    TracecatConflictError,
    TracecatValidationError,
)
from tracecat.identifiers.workflow import generate_exec_id
from tracecat.response_actions.calls import (
    AGENT_PROMPT_ARG,
    build_action_call,
    build_call_inputs,
    reads_run_result,
)
from tracecat.response_actions.case_events import (
    case_of_response_run,
    record_response_dispatch,
)
from tracecat.response_actions.enums import (
    ResponseActionCallKind,
    ResponseActionErrorCode,
)
from tracecat.response_actions.finished_runs import read_finished_run
from tracecat.response_actions.service import ResponseActionsService, call_of
from tracecat.workflow.executions.schemas import WorkflowExecutionCreateResponse
from tracecat.workflow.executions.service import WorkflowExecutionsService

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
    revert_args = revert_target.args
    if revert_target.agent_preset_id is not None:
        # An agent's prompt is evaluated the way an action's arguments are
        if revert_target.prompt is None:
            raise TracecatValidationError("The revert agent has no prompt")
        revert_args = {AGENT_PROMPT_ARG: revert_target.prompt}
    run = await read_finished_run(
        service, executions, wf_exec_id, with_result=reads_run_result(revert_args)
    )
    case_id = await case_of_response_run(
        service.session, service.workspace_id, wf_exec_id, run.correlation_id
    )
    inputs = run.inputs
    action_args: dict[str, Any] | None = None
    payload: Any
    if revert_target.runs_as_action:
        action_args, payload = build_action_call(
            revert_args,
            call=ResponseActionCallKind.REVERT,
            inputs=inputs,
            result=run.result,
        )
    else:
        payload = build_call_inputs(
            revert_args,
            call=ResponseActionCallKind.REVERT,
            inputs=inputs,
            result=run.result,
        )
        if run.on_case_task and isinstance(inputs, dict) and isinstance(payload, dict):
            # The revert runs on the same case task as the run it reverts
            payload = {
                **payload,
                **{key: inputs[key] for key in ("case_id", "task_id") if key in inputs},
            }
    revert = await service.claim_revert(
        wf_exec_id,
        run.run_id,
        replace=await _replaceable_revert(service, executions, wf_exec_id, run.run_id),
    )
    try:
        if revert_target.agent_preset_id is not None:
            assert action_args is not None
            target = await service.build_call_target(
                response_action,
                ResponseActionCallKind.REVERT,
                prompt=action_args[AGENT_PROMPT_ARG],
                case_id=case_id,
            )
        else:
            target = await service.build_call_target(
                response_action, ResponseActionCallKind.REVERT, action_args=action_args
            )
        async with service.starting(target):
            execution_id = None
            if case_id is not None:
                execution_id = generate_exec_id(target.wf_id)
                await record_response_dispatch(
                    service.session,
                    service.role,
                    case_id,
                    ResponseRevertEvent(
                        response_action_id=response_action.id,
                        execution_id=execution_id,
                        source_execution_id=run.wf_exec_id,
                        source_run_id=run.run_id,
                        attempt=revert.attempt,
                    ),
                )
                await service.session.commit()
            response = executions.create_workflow_execution_nowait(
                dsl=target.dsl,
                wf_id=target.wf_id,
                wf_exec_id=execution_id,
                payload=payload,
                registry_lock=target.registry_lock,
                correlation_id=run.correlation_id,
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
