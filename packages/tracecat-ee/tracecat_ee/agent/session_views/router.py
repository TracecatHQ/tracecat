"""Public API for saved agent session views."""

import uuid

from fastapi import APIRouter, Query, status

from tracecat import config
from tracecat.agent.session.view_schemas import (
    AgentSessionViewOrder,
    AgentSessionViewQuery,
    AgentSessionViewRead,
)
from tracecat.auth.dependencies import WorkspaceActorRouteRole
from tracecat.authz.controls import require_scope
from tracecat.db.dependencies import AsyncDBSession
from tracecat.pagination import CursorPaginatedResponse, PageParams
from tracecat.views.schemas import ViewPinUpdate
from tracecat_ee.agent.session_views.service import AgentSessionViewsService
from tracecat_ee.views.errors import VIEW_REQUEST_ERRORS, view_http_error
from tracecat_ee.views.schemas import ViewCreate, ViewUpdate

type AgentSessionViewCreate = ViewCreate[AgentSessionViewQuery, AgentSessionViewOrder]
type AgentSessionViewUpdate = ViewUpdate[AgentSessionViewQuery, AgentSessionViewOrder]

router = APIRouter(prefix="/agent/session-views", tags=["agent-session-views"])


@router.get("")
@require_scope("agent:read")
async def list_agent_session_views(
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
) -> CursorPaginatedResponse[AgentSessionViewRead]:
    """List saved views: shared ones and the requesting user's personal ones."""
    return await AgentSessionViewsService(session, role).list_views(
        PageParams(limit=limit, cursor=cursor), pinned_only=pinned
    )


@router.post("", status_code=status.HTTP_201_CREATED)
@require_scope("agent:read")
async def create_agent_session_view(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    params: AgentSessionViewCreate,
) -> AgentSessionViewRead:
    """Save a view. Sharing it with the workspace requires agent:update."""
    try:
        return await AgentSessionViewsService(session, role).create_view(params)
    except VIEW_REQUEST_ERRORS as exc:
        raise view_http_error(exc) from exc


@router.get("/{view_id}")
@require_scope("agent:read")
async def get_agent_session_view(
    *, role: WorkspaceActorRouteRole, session: AsyncDBSession, view_id: uuid.UUID
) -> AgentSessionViewRead:
    """Get a saved view."""
    try:
        return await AgentSessionViewsService(session, role).get_view(view_id)
    except VIEW_REQUEST_ERRORS as exc:
        raise view_http_error(exc) from exc


@router.patch("/{view_id}")
@require_scope("agent:read")
async def update_agent_session_view(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    view_id: uuid.UUID,
    params: AgentSessionViewUpdate,
) -> AgentSessionViewRead:
    """Change a view you own, or a shared view if you have agent:update."""
    try:
        return await AgentSessionViewsService(session, role).update_view(
            view_id, params
        )
    except VIEW_REQUEST_ERRORS as exc:
        raise view_http_error(exc) from exc


@router.delete("/{view_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_scope("agent:read")
async def delete_agent_session_view(
    *, role: WorkspaceActorRouteRole, session: AsyncDBSession, view_id: uuid.UUID
) -> None:
    """Delete a view you own, or a shared view if you have agent:update."""
    try:
        await AgentSessionViewsService(session, role).delete_view(view_id)
    except VIEW_REQUEST_ERRORS as exc:
        raise view_http_error(exc) from exc


@router.put("/{view_id}/pin")
@require_scope("agent:read")
async def pin_agent_session_view(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    view_id: uuid.UUID,
    params: ViewPinUpdate,
) -> AgentSessionViewRead:
    """Show a saved view in your sidebar."""
    try:
        return await AgentSessionViewsService(session, role).pin_view(
            view_id, position=params.position
        )
    except VIEW_REQUEST_ERRORS as exc:
        raise view_http_error(exc) from exc


@router.delete("/{view_id}/pin", status_code=status.HTTP_204_NO_CONTENT)
@require_scope("agent:read")
async def unpin_agent_session_view(
    *, role: WorkspaceActorRouteRole, session: AsyncDBSession, view_id: uuid.UUID
) -> None:
    """Remove a view from your sidebar."""
    await AgentSessionViewsService(session, role).unpin_view(view_id)
