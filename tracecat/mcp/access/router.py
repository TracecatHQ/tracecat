from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, status

from tracecat.auth.dependencies import WorkspaceUserPathRole
from tracecat.authz.controls import require_scope
from tracecat.db.dependencies import AsyncDBSession
from tracecat.exceptions import TracecatValidationError
from tracecat.mcp.access.schemas import MCPAccessUserRead
from tracecat.mcp.access.service import MCPAccessService
from tracecat.mcp.access.types import MCPAccessStatus, MCPCredentialType
from tracecat.pagination import CursorPaginatedResponse, CursorPaginationParams

router = APIRouter(
    prefix="/workspaces/{workspace_id}/mcp-access",
    tags=["mcp_access"],
)


@router.get("/users", response_model=CursorPaginatedResponse[MCPAccessUserRead])
@require_scope("workspace:read")
async def list_mcp_access_users(
    *,
    role: WorkspaceUserPathRole,
    session: AsyncDBSession,
    limit: int = Query(default=20, ge=1, le=100),
    cursor: str | None = Query(default=None),
    reverse: bool = Query(default=False),
    status_filter: MCPAccessStatus | None = Query(default=None, alias="status"),
    credential_type: MCPCredentialType | None = Query(default=None),
) -> CursorPaginatedResponse[MCPAccessUserRead]:
    """List users with MCP credentials and their client connections.

    Callers without `workspace:update` only see their own entry.
    """
    service = MCPAccessService(session, role=role)
    try:
        return await service.list_users(
            CursorPaginationParams(limit=limit, cursor=cursor, reverse=reverse),
            status=status_filter,
            credential_type=credential_type,
        )
    except TracecatValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
