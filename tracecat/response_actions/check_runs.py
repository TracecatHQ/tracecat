"""Runs of a response action, and the checks of them."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from tracecat.cases.event_schemas import ResponsePostCheckEvent, ResponsePreCheckEvent
from tracecat.db.models import CaseTask, ResponseAction
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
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
    ResponseActionKind,
)
from tracecat.response_actions.finished_runs import read_finished_run
from tracecat.response_actions.refs import ResponseActionIdentifier
from tracecat.response_actions.schemas import (
    ResponseActionCheckRunCreate,
    ResponseActionRunCreate,
)
from tracecat.response_actions.service import ResponseActionsService, call_of
from tracecat.workflow.executions.correlation import (
    build_case_task_correlation_id,
)
from tracecat.workflow.executions.schemas import WorkflowExecutionCreateResponse
from tracecat.workflow.executions.service import WorkflowExecutionsService


async def build_run_inputs(
    service: ResponseActionsService,
    response_action: ResponseAction,
    params: ResponseActionRunCreate,
) -> tuple[Any, CaseTask | None]:
    """Trigger inputs of a run of a response action, and the case task it is for.

    Raises:
        TracecatNotFoundError: If the case task does not use the response action.
    """
    inputs = params.inputs if isinstance(params.inputs, dict) else None
    payload = params.inputs
    # A workflow's saved args are the base of its trigger payload; an
    # action's are its arguments and stay out of TRIGGER
    base: dict[str, Any] = (
        dict(response_action.args or {})
        if response_action.kind == ResponseActionKind.WORKFLOW.value
        else {}
    )
    if base and (inputs is not None or params.inputs is None):
        payload = {**base, **(inputs or {})}
    if params.case_task_id is None:
        return payload, None
    task = await service.session.scalar(
        select(CaseTask).where(
            CaseTask.workspace_id == service.workspace_id,
            CaseTask.id == params.case_task_id,
            CaseTask.response_action_id == response_action.id,
        )
    )
    if task is None:
        raise TracecatNotFoundError("Case task not found")
    # Same as running the task: its saved values are the base, and the
    # run sees the case and task it belongs to under TRIGGER
    payload = {
        **base,
        **(task.default_trigger_values or {}),
        **(inputs or {}),
        "case_id": str(task.case_id),
        "task_id": str(task.id),
    }
    return payload, task


async def start_check_run(
    service: ResponseActionsService,
    executions: WorkflowExecutionsService,
    response_action_id: ResponseActionIdentifier,
    params: ResponseActionCheckRunCreate,
) -> WorkflowExecutionCreateResponse:
    """Start the check of a run of a response action, without starting the run.

    The check reads the inputs of the run from ``TRIGGER``. Started from a
    finished run, those are the inputs of that run and ``RUN.result`` is what
    it returned. Otherwise they are the inputs a run would start with, and
    ``RUN.result`` is empty. A check workflow starts with the check args
    evaluated against them, or with the inputs themselves when there are none.

    Raises:
        TracecatNotFoundError: If the response action, the case task or the
            run does not exist.
        TracecatValidationError: If the response action has no check, its
            arguments cannot be evaluated, or the run is not a completed run
            of the response action.
    """
    response_action = await service.get_response_action(response_action_id)
    check_target = call_of(response_action, ResponseActionCallKind.CHECK)
    if not check_target.is_set:
        raise TracecatValidationError("The response action has no check")
    check_args = check_target.args
    if check_target.agent_preset_id is not None:
        # An agent's prompt is evaluated the way an action's arguments are
        if check_target.prompt is None:
            raise TracecatValidationError("The check agent has no prompt")
        check_args = {AGENT_PROMPT_ARG: check_target.prompt}
    result: Any = None
    run = None
    if params.wf_exec_id is None:
        inputs, task = await build_run_inputs(service, response_action, params)
        case_id = task.case_id if task is not None else None
        correlation_id = (
            build_case_task_correlation_id(task.id) if task is not None else None
        )
    else:
        of_run = await service.response_action_of_run(params.wf_exec_id)
        if of_run.id != response_action.id:
            raise TracecatValidationError("The run is not of this response action")
        run = await read_finished_run(
            service,
            executions,
            params.wf_exec_id,
            with_result=reads_run_result(check_args),
        )
        inputs, result = run.inputs, run.result
        # The check runs on the same case task as the run it checks
        correlation_id = run.correlation_id
        case_id = await case_of_response_run(
            service.session, service.workspace_id, params.wf_exec_id, correlation_id
        )
    action_args: dict[str, Any] | None = None
    payload: Any
    if check_target.runs_as_action:
        action_args, payload = build_action_call(
            check_args, call=ResponseActionCallKind.CHECK, inputs=inputs, result=result
        )
    else:
        payload = build_call_inputs(
            check_args, call=ResponseActionCallKind.CHECK, inputs=inputs, result=result
        )
        if (
            correlation_id is not None
            and isinstance(inputs, dict)
            and isinstance(payload, dict)
        ):
            # The check runs on the same case task as the run it checks
            payload = {
                **payload,
                **{key: inputs[key] for key in ("case_id", "task_id") if key in inputs},
            }
    if check_target.agent_preset_id is not None:
        assert action_args is not None
        target = await service.build_call_target(
            response_action,
            ResponseActionCallKind.CHECK,
            prompt=action_args[AGENT_PROMPT_ARG],
            case_id=case_id,
        )
    else:
        target = await service.build_call_target(
            response_action, ResponseActionCallKind.CHECK, action_args=action_args
        )
    async with service.starting(target):
        execution_id = None
        if case_id is not None:
            execution_id = generate_exec_id(target.wf_id)
            event = (
                ResponsePreCheckEvent(
                    response_action_id=response_action.id, execution_id=execution_id
                )
                if run is None
                else ResponsePostCheckEvent(
                    response_action_id=response_action.id,
                    execution_id=execution_id,
                    source_execution_id=run.wf_exec_id,
                    source_run_id=run.run_id,
                )
            )
            await record_response_dispatch(
                service.session, service.role, case_id, event
            )
            await service.session.commit()
        response = executions.create_workflow_execution_nowait(
            dsl=target.dsl,
            wf_id=target.wf_id,
            wf_exec_id=execution_id,
            payload=payload,
            registry_lock=target.registry_lock,
            correlation_id=correlation_id,
            on_start_failed=service.background_start_cleanup(target),
        )
    await service.record_check(response["wf_exec_id"])
    await service.record_agent_run(target, response["wf_exec_id"])
    if target.agent_session_id is not None:
        response["agent_session_id"] = target.agent_session_id
    return response
