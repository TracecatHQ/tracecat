"""Runs of a response action, and the checks of them."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from typing import Any

from sqlalchemy import select

from tracecat.case_types.service import (
    record_case_task_run,
    render_case_task_run_text,
)
from tracecat.cases.event_schemas import (
    ResponseActivityVariant,
    ResponsePostCheckEvent,
    ResponsePreCheckEvent,
    ResponseRunEvent,
)
from tracecat.db.models import CaseTask, ResponseAction
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.identifiers.workflow import WorkflowExecutionID, generate_exec_id
from tracecat.response_actions.calls import (
    build_call_payload,
    call_args_of,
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
from tracecat.response_actions.types import ResponseActionRunTarget
from tracecat.workflow.executions.correlation import (
    build_case_task_correlation_id,
)
from tracecat.workflow.executions.schemas import WorkflowExecutionCreateResponse
from tracecat.workflow.executions.service import WorkflowExecutionsService


def _saved_inputs(response_action: ResponseAction) -> dict[str, Any]:
    # A workflow's saved args are the base of its trigger payload; an
    # action's are its arguments and stay out of TRIGGER
    if response_action.kind == ResponseActionKind.WORKFLOW.value:
        return dict(response_action.args or {})
    return {}


def case_task_run_inputs(
    response_action: ResponseAction, task: CaseTask, inputs: dict[str, Any] | None
) -> dict[str, Any]:
    """Trigger inputs of a run started from a case task.

    The task's saved values are the base, and the run sees the case and task
    it belongs to under ``TRIGGER``.
    """
    return {
        **_saved_inputs(response_action),
        **(task.default_trigger_values or {}),
        **(inputs or {}),
        "case_id": str(task.case_id),
        "task_id": str(task.id),
    }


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
    base = _saved_inputs(response_action)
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
    return case_task_run_inputs(response_action, task, inputs), task


async def start_target(
    service: ResponseActionsService,
    executions: WorkflowExecutionsService,
    target: ResponseActionRunTarget,
    payload: Any,
    *,
    correlation_id: str | None,
    case_id: uuid.UUID | None = None,
    case_event: Callable[[WorkflowExecutionID], ResponseActivityVariant] | None = None,
    wait_for_start: bool = False,
    trigger_chain: Sequence[uuid.UUID] = (),
) -> WorkflowExecutionCreateResponse:
    """Start a target in the background, or wait for the start with
    ``wait_for_start``. Its agent session is deleted if the start fails.

    Args:
        case_id: The case the run is for. With ``case_event``, the run's
            dispatch is recorded in the case's activity before it starts.
        case_event: The dispatch event of the run, given its execution ID.
    """
    async with service.starting(target):
        wf_exec_id: WorkflowExecutionID | None = None
        if case_id is not None and case_event is not None:
            wf_exec_id = generate_exec_id(target.wf_id)
            await record_response_dispatch(
                service.session, service.role, case_id, case_event(wf_exec_id)
            )
            await service.session.commit()
        if wait_for_start:
            return await executions.create_workflow_execution_wait_for_start(
                dsl=target.dsl,
                wf_id=target.wf_id,
                wf_exec_id=wf_exec_id,
                payload=payload,
                registry_lock=target.registry_lock,
                correlation_id=correlation_id,
                trigger_chain=trigger_chain,
            )
        return executions.create_workflow_execution_nowait(
            dsl=target.dsl,
            wf_id=target.wf_id,
            wf_exec_id=wf_exec_id,
            payload=payload,
            registry_lock=target.registry_lock,
            correlation_id=correlation_id,
            trigger_chain=trigger_chain,
            on_start_failed=service.background_start_cleanup(target),
        )


async def record_started(
    service: ResponseActionsService,
    target: ResponseActionRunTarget,
    response: WorkflowExecutionCreateResponse,
) -> WorkflowExecutionCreateResponse:
    """Link a started run to its agent session, and return the session's ID."""
    await service.record_agent_run(target, response["wf_exec_id"])
    if target.agent_session_id is not None:
        response["agent_session_id"] = target.agent_session_id
    return response


async def start_run(
    service: ResponseActionsService,
    executions: WorkflowExecutionsService,
    response_action: ResponseAction,
    payload: Any,
    *,
    task: CaseTask | None,
    wait_for_start: bool = False,
    trigger_chain: Sequence[uuid.UUID] = (),
) -> WorkflowExecutionCreateResponse:
    """Start a run of a response action, on the case task it is for.

    A run from a case task correlates to the task, and keeps the task's text
    as rendered before the run started.
    """
    run_text = (
        await render_case_task_run_text(service.session, service.role, task)
        if task is not None
        else None
    )
    target = await service.build_run_target(
        response_action, case_id=task.case_id if task is not None else None
    )
    response = await start_target(
        service,
        executions,
        target,
        payload,
        correlation_id=(
            build_case_task_correlation_id(task.id) if task is not None else None
        ),
        case_id=task.case_id if task is not None else None,
        case_event=lambda execution_id: ResponseRunEvent(
            response_action_id=response_action.id, execution_id=execution_id
        ),
        wait_for_start=wait_for_start,
        trigger_chain=trigger_chain,
    )
    response = await record_started(service, target, response)
    if task is not None:
        await record_case_task_run(
            service.session, task, response["wf_exec_id"], run_text
        )
    return response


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
    check_args = call_args_of(check_target, ResponseActionCallKind.CHECK)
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
    built = build_call_payload(
        check_target,
        check_args,
        call=ResponseActionCallKind.CHECK,
        inputs=inputs,
        result=result,
        # A run with any correlation ID keeps its case and task IDs, as before
        keep_case_task=correlation_id is not None,
    )
    target = await service.build_call_target(
        response_action,
        ResponseActionCallKind.CHECK,
        action_args=built.action_args,
        agent_prompt=built.agent_prompt,
        case_id=case_id,
    )

    def check_event(execution_id: WorkflowExecutionID) -> ResponseActivityVariant:
        if run is None:
            return ResponsePreCheckEvent(
                response_action_id=response_action.id, execution_id=execution_id
            )
        return ResponsePostCheckEvent(
            response_action_id=response_action.id,
            execution_id=execution_id,
            source_execution_id=run.wf_exec_id,
            source_run_id=run.run_id,
        )

    response = await start_target(
        service,
        executions,
        target,
        built.payload,
        correlation_id=correlation_id,
        case_id=case_id,
        case_event=check_event,
    )
    await service.record_check(response["wf_exec_id"])
    return await record_started(service, target, response)
