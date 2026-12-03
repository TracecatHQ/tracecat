from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, status
from sqlalchemy import select

from tracecat import config
from tracecat.auth.dependencies import WorkspaceActorRouteRole
from tracecat.authz.controls import require_scope
from tracecat.db.dependencies import AsyncDBSession
from tracecat.db.models import CaseTask
from tracecat.exceptions import (
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.pagination import Page, PageParams, PaginationError
from tracecat.response_actions.d3fend import list_d3fend_techniques
from tracecat.response_actions.enums import (
    D3FENDTactic,
    ResponseActionKind,
    ResponseActionSortBy,
)
from tracecat.response_actions.schemas import (
    D3FEND_TECHNIQUE_ID_MAX_LENGTH,
    D3FEND_TECHNIQUE_ID_PATTERN,
    D3FENDCatalogRead,
    ResponseActionCreate,
    ResponseActionRead,
    ResponseActionRunCreate,
    ResponseActionUpdate,
)
from tracecat.response_actions.service import ResponseActionsService
from tracecat.workflow.executions.correlation import build_case_task_correlation_id
from tracecat.workflow.executions.schemas import WorkflowExecutionCreateResponse
from tracecat.workflow.executions.service import WorkflowExecutionsService

router = APIRouter(prefix="/response-actions", tags=["response-actions"])
d3fend_router = APIRouter(prefix="/d3fend", tags=["response-actions"])


@router.get("", response_model=Page[ResponseActionRead])
@require_scope("case:read")
async def list_response_actions(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    limit: Annotated[
        int,
        Query(ge=config.TRACECAT__LIMIT_MIN, le=config.TRACECAT__LIMIT_CURSOR_MAX),
    ] = config.TRACECAT__LIMIT_DEFAULT,
    cursor: Annotated[str | None, Query()] = None,
    search: Annotated[str | None, Query(max_length=255)] = None,
    kind: Annotated[ResponseActionKind | None, Query()] = None,
    d3fend_technique: Annotated[
        str | None,
        Query(
            pattern=D3FEND_TECHNIQUE_ID_PATTERN,
            max_length=D3FEND_TECHNIQUE_ID_MAX_LENGTH,
            description="D3FEND technique ID; also matches techniques below it.",
        ),
    ] = None,
    d3fend_tactic: Annotated[D3FENDTactic | None, Query()] = None,
    sort_by: Annotated[ResponseActionSortBy, Query()] = ResponseActionSortBy.NAME,
    descending: Annotated[bool, Query()] = False,
) -> Page[ResponseActionRead]:
    """List the workflows and actions that tasks and comment commands may run."""
    try:
        return await ResponseActionsService(session, role=role).list_response_actions(
            page=PageParams(limit=limit, cursor=cursor),
            search=search,
            kind=kind,
            d3fend_technique=d3fend_technique,
            d3fend_tactic=d3fend_tactic,
            sort_by=sort_by,
            descending=descending,
        )
    except PaginationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=e.detail or str(e)
        ) from e


@router.post("", status_code=status.HTTP_201_CREATED)
@require_scope("workflow:update")
async def create_response_action(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    params: ResponseActionCreate,
) -> ResponseActionRead:
    """Add a workflow or registry action to the response actions."""
    service = ResponseActionsService(session, role=role)
    try:
        response_action = await service.create_response_action(params)
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
        ) from e
    except TracecatConflictError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"message": str(e), **(e.detail or {})},
        ) from e
    return (await service.to_read([response_action]))[0]


@router.patch("/{response_action_id}")
@require_scope("workflow:update")
async def update_response_action(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    response_action_id: uuid.UUID,
    params: ResponseActionUpdate,
) -> ResponseActionRead:
    """Update a response action's title, description, arguments or custom icon."""
    service = ResponseActionsService(session, role=role)
    try:
        response_action = await service.update_response_action(
            response_action_id, params
        )
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
        ) from e
    return (await service.to_read([response_action]))[0]


@router.delete("/{response_action_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_scope("workflow:update")
async def delete_response_action(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    response_action_id: uuid.UUID,
) -> None:
    """Remove a response action. Fails with 409 while case tasks use it."""
    try:
        await ResponseActionsService(session, role=role).delete_response_action(
            response_action_id
        )
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except TracecatConflictError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"message": str(e), **(e.detail or {})},
        ) from e


@router.post("/{response_action_id}/runs", status_code=status.HTTP_202_ACCEPTED)
@require_scope("workflow:execute")
async def create_response_action_run(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    response_action_id: uuid.UUID,
    params: ResponseActionRunCreate,
) -> WorkflowExecutionCreateResponse:
    """Start a run of a response action, optionally on behalf of a case task."""
    service = ResponseActionsService(session, role=role)
    try:
        response_action = await service.get_response_action(response_action_id)
        correlation_id: str | None = None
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
        if params.case_task_id is not None:
            task = await session.scalar(
                select(CaseTask).where(
                    CaseTask.workspace_id == role.workspace_id,
                    CaseTask.id == params.case_task_id,
                    CaseTask.response_action_id == response_action.id,
                )
            )
            if task is None:
                raise TracecatNotFoundError("Case task not found")
            correlation_id = build_case_task_correlation_id(task.id)
            # Same as running the task: its saved values are the base, and the
            # run sees the case and task it belongs to under TRIGGER
            payload = {
                **base,
                **(task.default_trigger_values or {}),
                **(inputs or {}),
                "case_id": str(task.case_id),
                "task_id": str(task.id),
            }
        target = await service.build_run_target(response_action)
        executions = await WorkflowExecutionsService.connect(role=role)
        return executions.create_workflow_execution_nowait(
            dsl=target.dsl,
            wf_id=target.wf_id,
            payload=payload,
            registry_lock=target.registry_lock,
            correlation_id=correlation_id,
        )
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "type": "TracecatValidationError",
                "message": str(e),
                "detail": e.detail,
            },
        ) from e


@d3fend_router.get("/techniques")
@require_scope("case:read")
async def list_d3fend_catalog_techniques(
    role: WorkspaceActorRouteRole,
    tactic: Annotated[D3FENDTactic | None, Query()] = None,
    search: Annotated[str | None, Query(max_length=255)] = None,
) -> D3FENDCatalogRead:
    """List the bundled MITRE D3FEND techniques for tagging response actions.

    The catalog is a fixed set of a few hundred techniques, so it is returned
    whole rather than paginated.
    """
    return list_d3fend_techniques(tactic=tactic, search=search)
