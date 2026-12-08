"""HTTP routes for agent peer groups."""

import uuid
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status

from tracecat import config
from tracecat.agent.peers.schemas import (
    AgentPeerGroupCreate,
    AgentPeerGroupMemberCreate,
    AgentPeerGroupMemberRead,
    AgentPeerGroupRead,
)
from tracecat.agent.peers.service import AgentPeerGroupService
from tracecat.auth.dependencies import WorkspaceActorRouteRole
from tracecat.authz.controls import require_scope
from tracecat.db.dependencies import AsyncDBSession
from tracecat.exceptions import (
    TracecatAuthorizationError,
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.pagination import Page, PageParams, PaginationError

router = APIRouter(prefix="/agent-peer-groups", tags=["agent-peer-groups"])

Limit = Annotated[
    int, Query(ge=config.TRACECAT__LIMIT_MIN, le=config.TRACECAT__LIMIT_CURSOR_MAX)
]


def _http_error(e: Exception) -> HTTPException:
    match e:
        case TracecatNotFoundError():
            code = status.HTTP_404_NOT_FOUND
        case TracecatAuthorizationError():
            code = status.HTTP_403_FORBIDDEN
        case TracecatConflictError():
            code = status.HTTP_409_CONFLICT
        case _:
            code = status.HTTP_400_BAD_REQUEST
    return HTTPException(status_code=code, detail=str(e))


@router.get("", response_model=Page[AgentPeerGroupRead])
@require_scope("agent:read")
async def list_agent_peer_groups(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    limit: Limit = config.TRACECAT__LIMIT_DEFAULT,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[AgentPeerGroupRead]:
    """List the workspace's agent peer groups, newest first."""
    try:
        page = await AgentPeerGroupService(session, role=role).list_groups(
            PageParams(limit=limit, cursor=cursor)
        )
    except PaginationError as e:
        raise _http_error(e) from e
    return Page(
        items=[AgentPeerGroupRead.model_validate(group) for group in page.items],
        next_cursor=page.next_cursor,
        prev_cursor=page.prev_cursor,
    )


@router.post("", status_code=status.HTTP_201_CREATED)
@require_scope("agent:create")
async def create_agent_peer_group(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    params: AgentPeerGroupCreate,
) -> AgentPeerGroupRead:
    """Create an agent peer group."""
    try:
        group = await AgentPeerGroupService(session, role=role).create_group(params)
    except TracecatConflictError as e:
        raise _http_error(e) from e
    return AgentPeerGroupRead.model_validate(group)


@router.get("/{group_id}")
@require_scope("agent:read")
async def get_agent_peer_group(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    group_id: uuid.UUID,
) -> AgentPeerGroupRead:
    """Get an agent peer group."""
    try:
        group = await AgentPeerGroupService(session, role=role).get_group(group_id)
    except TracecatNotFoundError as e:
        raise _http_error(e) from e
    return AgentPeerGroupRead.model_validate(group)


@router.delete("/{group_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_scope("agent:delete")
async def delete_agent_peer_group(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    group_id: uuid.UUID,
) -> None:
    """Delete an agent peer group. Its sessions stay but can no longer message."""
    try:
        await AgentPeerGroupService(session, role=role).delete_group(group_id)
    except TracecatNotFoundError as e:
        raise _http_error(e) from e


@router.get("/{group_id}/members", response_model=Page[AgentPeerGroupMemberRead])
@require_scope("agent:read")
async def list_agent_peer_group_members(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    group_id: uuid.UUID,
    limit: Limit = config.TRACECAT__LIMIT_DEFAULT,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[AgentPeerGroupMemberRead]:
    """List the sessions in an agent peer group, oldest member first."""
    try:
        return await AgentPeerGroupService(session, role=role).list_members(
            group_id, PageParams(limit=limit, cursor=cursor)
        )
    except (TracecatNotFoundError, PaginationError) as e:
        raise _http_error(e) from e


@router.post("/{group_id}/members", status_code=status.HTTP_201_CREATED)
@require_scope("agent:execute")
async def add_agent_peer_group_member(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    group_id: uuid.UUID,
    params: AgentPeerGroupMemberCreate,
) -> AgentPeerGroupMemberRead:
    """Add a root agent session you can act on to a peer group."""
    try:
        return await AgentPeerGroupService(session, role=role).add_member(
            group_id, params.session_id
        )
    except (
        TracecatNotFoundError,
        TracecatAuthorizationError,
        TracecatConflictError,
        TracecatValidationError,
    ) as e:
        raise _http_error(e) from e


@router.delete(
    "/{group_id}/members/{session_id}", status_code=status.HTTP_204_NO_CONTENT
)
@require_scope("agent:execute")
async def remove_agent_peer_group_member(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    group_id: uuid.UUID,
    session_id: uuid.UUID,
) -> None:
    """Remove a session you can act on from a peer group."""
    try:
        await AgentPeerGroupService(session, role=role).remove_member(
            group_id, session_id
        )
    except (TracecatNotFoundError, TracecatAuthorizationError) as e:
        raise _http_error(e) from e
