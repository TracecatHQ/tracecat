from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Path, Query, status
from sqlalchemy import select

from tracecat import config
from tracecat.auth.dependencies import WorkspaceActorRouteRole
from tracecat.authz.controls import require_scope
from tracecat.case_types.service import (
    record_case_task_run,
    render_case_task_run_text,
)
from tracecat.db.dependencies import AsyncDBSession
from tracecat.db.models import CaseTask
from tracecat.exceptions import (
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.pagination import Page, PageParams, PaginationError
from tracecat.response_actions.defend import list_defend_techniques
from tracecat.response_actions.enums import (
    DefendTactic,
    ResponseActionKind,
    ResponseActionSortBy,
)
from tracecat.response_actions.refs import ResponseActionIdentifier
from tracecat.response_actions.revert_runs import start_revert_run
from tracecat.response_actions.schemas import (
    DEFEND_TECHNIQUE_ID_MAX_LENGTH,
    DEFEND_TECHNIQUE_ID_PATTERN,
    DefendCatalogRead,
    ResponseActionCreate,
    ResponseActionRead,
    ResponseActionRevertRunCreate,
    ResponseActionRunCreate,
    ResponseActionUpdate,
)
from tracecat.response_actions.service import ResponseActionsService
from tracecat.workflow.executions.correlation import (
    build_case_task_correlation_id,
)
from tracecat.workflow.executions.schemas import WorkflowExecutionCreateResponse
from tracecat.workflow.executions.service import (
    WorkflowExecutionsService,
)

ResponseActionPathIdentifier = Annotated[
    ResponseActionIdentifier, Path(description="The response action's ref or ID.")
]

router = APIRouter(prefix="/response-actions", tags=["response-actions"])
defend_router = APIRouter(prefix="/defend", tags=["response-actions"])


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
    defend_technique: Annotated[
        str | None,
        Query(
            pattern=DEFEND_TECHNIQUE_ID_PATTERN,
            max_length=DEFEND_TECHNIQUE_ID_MAX_LENGTH,
            description="D3FEND technique ID; also matches techniques below it.",
        ),
    ] = None,
    defend_tactic: Annotated[DefendTactic | None, Query()] = None,
    revertible: Annotated[
        bool | None,
        Query(description="True for those with a revert action, false for the rest."),
    ] = None,
    sort_by: Annotated[ResponseActionSortBy, Query()] = ResponseActionSortBy.NAME,
    descending: Annotated[bool, Query()] = False,
) -> Page[ResponseActionRead]:
    """List the workflows and actions that tasks and comment commands may run."""
    try:
        return await ResponseActionsService(session, role=role).list_response_actions(
            page=PageParams(limit=limit, cursor=cursor),
            search=search,
            kind=kind,
            defend_technique=defend_technique,
            defend_tactic=defend_tactic,
            revertible=revertible,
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
    response_action_id: ResponseActionPathIdentifier,
    params: ResponseActionUpdate,
) -> ResponseActionRead:
    """Update a response action's ref, title, description, arguments, icon or revert action.

    Changing the ref fails with 409 while a case type or case task uses it.
    """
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
    except TracecatConflictError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"message": str(e), **(e.detail or {})},
        ) from e
    return (await service.to_read([response_action]))[0]


@router.delete("/{response_action_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_scope("workflow:update")
async def delete_response_action(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    response_action_id: ResponseActionPathIdentifier,
) -> None:
    """Remove a response action.

    Fails with 409 while case tasks use it or it is another's revert action.
    """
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
    response_action_id: ResponseActionPathIdentifier,
    params: ResponseActionRunCreate,
) -> WorkflowExecutionCreateResponse:
    """Start a run of a response action, optionally on behalf of a case task."""
    service = ResponseActionsService(session, role=role)
    try:
        response_action = await service.get_response_action(response_action_id)
        correlation_id: str | None = None
        task: CaseTask | None = None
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
        run_text = (
            await render_case_task_run_text(session, role, task)
            if task is not None
            else None
        )
        executions = await WorkflowExecutionsService.connect(role=role)
        response = executions.create_workflow_execution_nowait(
            dsl=target.dsl,
            wf_id=target.wf_id,
            payload=payload,
            registry_lock=target.registry_lock,
            correlation_id=correlation_id,
        )
        if task is not None:
            await record_case_task_run(session, task, response["wf_exec_id"], run_text)
        return response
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


@router.post("/revert-runs", status_code=status.HTTP_202_ACCEPTED)
@require_scope("workflow:execute")
async def create_response_action_revert_run(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    params: ResponseActionRevertRunCreate,
) -> WorkflowExecutionCreateResponse:
    """Revert a completed run of a response action by running its revert action.

    The revert starts with the response action's revert args, evaluated against
    the run: `RUN.inputs` is what it was started with and `RUN.result` is what
    it returned. Without revert args it starts with the run's inputs. A run
    started from a case task is reverted on that task. Returns 409 when the
    run is already reverted or being reverted.
    """
    service = ResponseActionsService(session, role=role)
    try:
        executions = await WorkflowExecutionsService.connect(role=role)
        return await start_revert_run(service, executions, params.wf_exec_id)
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except TracecatConflictError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"message": str(e), **(e.detail or {})},
        ) from e
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "type": "TracecatValidationError",
                "message": str(e),
                "detail": e.detail,
            },
        ) from e


@defend_router.get("/techniques")
@require_scope("case:read")
async def list_defend_catalog_techniques(
    role: WorkspaceActorRouteRole,
    tactic: Annotated[DefendTactic | None, Query()] = None,
    search: Annotated[str | None, Query(max_length=255)] = None,
) -> DefendCatalogRead:
    """List the bundled MITRE D3FEND techniques for tagging response actions.

    The catalog is a fixed set of a few hundred techniques, so it is returned
    whole rather than paginated.
    """
    return list_defend_techniques(tactic=tactic, search=search)
