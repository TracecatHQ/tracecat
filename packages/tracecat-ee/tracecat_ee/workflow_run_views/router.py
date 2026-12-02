"""Public API for saved workflow run views."""

import uuid

from fastapi import APIRouter, Query, status

from tracecat import config
from tracecat.auth.dependencies import WorkspaceActorRouteRole
from tracecat.authz.controls import require_scope
from tracecat.db.dependencies import AsyncDBSession
from tracecat.pagination import CursorPaginatedResponse, PageParams
from tracecat.views.schemas import ViewPinUpdate
from tracecat.workflow.executions.view_schemas import (
    WorkflowRunViewOrder,
    WorkflowRunViewQuery,
    WorkflowRunViewRead,
)
from tracecat_ee.views.errors import VIEW_REQUEST_ERRORS, view_http_error
from tracecat_ee.views.schemas import ViewCreate, ViewUpdate
from tracecat_ee.workflow_run_views.service import WorkflowRunViewsService

type WorkflowRunViewCreate = ViewCreate[WorkflowRunViewQuery, WorkflowRunViewOrder]
type WorkflowRunViewUpdate = ViewUpdate[WorkflowRunViewQuery, WorkflowRunViewOrder]

router = APIRouter(prefix="/workflow-run-views", tags=["workflow-run-views"])


@router.get("")
@require_scope("workflow:read")
async def list_workflow_run_views(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    limit: int = Query(
        config.TRACECAT__LIMIT_DEFAULT,
        ge=config.TRACECAT__LIMIT_MIN,
        le=config.TRACECAT__LIMIT_CURSOR_MAX,
    ),
    cursor: str | None = Query(None, description="Continuation cursor"),
    pinned: bool = Query(
        False, description="Only views the requesting user pinned, in pin order"
    ),
) -> CursorPaginatedResponse[WorkflowRunViewRead]:
    """List saved views: shared ones and the requesting user's personal ones."""
    return await WorkflowRunViewsService(session, role).list_views(
        PageParams(limit=limit, cursor=cursor), pinned_only=pinned
    )


@router.post("", status_code=status.HTTP_201_CREATED)
@require_scope("workflow:read")
async def create_workflow_run_view(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    params: WorkflowRunViewCreate,
) -> WorkflowRunViewRead:
    """Save a view. Sharing it with the workspace requires workflow:update."""
    try:
        return await WorkflowRunViewsService(session, role).create_view(params)
    except VIEW_REQUEST_ERRORS as exc:
        raise view_http_error(exc) from exc


@router.get("/{view_id}")
@require_scope("workflow:read")
async def get_workflow_run_view(
    *, role: WorkspaceActorRouteRole, session: AsyncDBSession, view_id: uuid.UUID
) -> WorkflowRunViewRead:
    """Get a saved view."""
    try:
        return await WorkflowRunViewsService(session, role).get_view(view_id)
    except VIEW_REQUEST_ERRORS as exc:
        raise view_http_error(exc) from exc


@router.patch("/{view_id}")
@require_scope("workflow:read")
async def update_workflow_run_view(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    view_id: uuid.UUID,
    params: WorkflowRunViewUpdate,
) -> WorkflowRunViewRead:
    """Change a view you own, or a shared view if you have workflow:update."""
    try:
        return await WorkflowRunViewsService(session, role).update_view(view_id, params)
    except VIEW_REQUEST_ERRORS as exc:
        raise view_http_error(exc) from exc


@router.delete("/{view_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_scope("workflow:read")
async def delete_workflow_run_view(
    *, role: WorkspaceActorRouteRole, session: AsyncDBSession, view_id: uuid.UUID
) -> None:
    """Delete a view you own, or a shared view if you have workflow:update."""
    try:
        await WorkflowRunViewsService(session, role).delete_view(view_id)
    except VIEW_REQUEST_ERRORS as exc:
        raise view_http_error(exc) from exc


@router.put("/{view_id}/pin")
@require_scope("workflow:read")
async def pin_workflow_run_view(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    view_id: uuid.UUID,
    params: ViewPinUpdate,
) -> WorkflowRunViewRead:
    """Show a saved view in your sidebar."""
    try:
        return await WorkflowRunViewsService(session, role).pin_view(
            view_id, position=params.position
        )
    except VIEW_REQUEST_ERRORS as exc:
        raise view_http_error(exc) from exc


@router.delete("/{view_id}/pin", status_code=status.HTTP_204_NO_CONTENT)
@require_scope("workflow:read")
async def unpin_workflow_run_view(
    *, role: WorkspaceActorRouteRole, session: AsyncDBSession, view_id: uuid.UUID
) -> None:
    """Remove a view from your sidebar."""
    await WorkflowRunViewsService(session, role).unpin_view(view_id)
