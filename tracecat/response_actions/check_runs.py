"""Runs of a response action, and the checks of them."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from tracecat.db.models import CaseTask, ResponseAction
from tracecat.exceptions import TracecatNotFoundError
from tracecat.response_actions.calls import build_check_inputs
from tracecat.response_actions.enums import (
    ResponseActionCallKind,
    ResponseActionKind,
)
from tracecat.response_actions.refs import ResponseActionIdentifier
from tracecat.response_actions.schemas import ResponseActionRunCreate
from tracecat.response_actions.service import ResponseActionsService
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
    params: ResponseActionRunCreate,
) -> WorkflowExecutionCreateResponse:
    """Start the check of a run of a response action, without starting the run.

    The check gets the inputs the run would start with. A check action
    reads them from ``TRIGGER`` in its arguments. A check workflow starts
    with the check args evaluated against them, or with the inputs
    themselves when there are none.

    Raises:
        TracecatNotFoundError: If the response action or the case task does
            not exist.
        TracecatValidationError: If the response action has no check, or its
            arguments cannot be evaluated.
    """
    response_action = await service.get_response_action(response_action_id)
    payload, task = await build_run_inputs(service, response_action, params)
    target = await service.build_call_target(
        response_action,
        ResponseActionCallKind.CHECK,
        case_id=task.case_id if task is not None else None,
    )
    async with service.starting(target):
        if response_action.check_workflow_id is not None:
            payload = build_check_inputs(response_action.check_args, inputs=payload)
        response = executions.create_workflow_execution_nowait(
            dsl=target.dsl,
            wf_id=target.wf_id,
            payload=payload,
            registry_lock=target.registry_lock,
            correlation_id=(
                build_case_task_correlation_id(task.id) if task is not None else None
            ),
            on_start_failed=service.background_start_cleanup(target),
        )
    await service.record_check(response["wf_exec_id"])
    await service.record_agent_run(target, response["wf_exec_id"])
    if target.agent_session_id is not None:
        response["agent_session_id"] = target.agent_session_id
    return response
