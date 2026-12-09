"""Routes for the content pack."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, status

from tracecat.auth.dependencies import WorkspaceActorRouteRole
from tracecat.authz.controls import require_scope
from tracecat.content_pack.schemas import (
    ConnectionTestRead,
    ConnectionTestRequest,
    ContentPackRead,
)
from tracecat.content_pack.service import (
    ContentPackDisabledError,
    ContentPackService,
)
from tracecat.db.dependencies import AsyncDBSession
from tracecat.exceptions import (
    TracecatAuthorizationError,
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)

router = APIRouter(prefix="/content-pack", tags=["content-pack"])


def _error_detail(
    exc: (
        TracecatAuthorizationError
        | TracecatValidationError
        | TracecatConflictError
        | TracecatNotFoundError
    ),
) -> str | dict[str, object]:
    detail = exc.detail if exc.detail is not None else str(exc)
    if isinstance(detail, dict) and "message" not in detail:
        return {**detail, "message": str(exc)}
    return detail


@router.get("", response_model=ContentPackRead)
@require_scope("agent:read")
async def get_content_pack(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> ContentPackRead:
    """Return the content pack with every status computed for this workspace."""
    try:
        return await ContentPackService(session, role=role).get_status()
    except ContentPackDisabledError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_error_detail(exc),
        ) from exc


@router.post(
    "/installation",
    response_model=ContentPackRead,
    status_code=status.HTTP_201_CREATED,
)
@require_scope(
    "agent:create",
    "agent:update",
    "table:create",
    "table:update",
    "workflow:create",
    "workflow:update",
    "schedule:create",
    "schedule:update",
)
async def install_content_pack(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> ContentPackRead:
    """Install the builtin resources that don't exist yet. Idempotent."""
    try:
        return await ContentPackService(session, role=role).install()
    except ContentPackDisabledError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_error_detail(exc),
        ) from exc
    except TracecatValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_error_detail(exc),
        ) from exc
    except TracecatNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_error_detail(exc),
        ) from exc
    except TracecatConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=_error_detail(exc),
        ) from exc


@router.post(
    "/connections/{connection_id}/test",
    response_model=ConnectionTestRead,
)
@require_scope("secret:update", "variable:update")
async def test_content_pack_connection(
    connection_id: str,
    request: ConnectionTestRequest | None = None,
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> ConnectionTestRead:
    """Run one advisory read probe for a built-in vendor connection."""
    try:
        return await ContentPackService(session, role=role).test_connection(
            connection_id, request
        )
    except ContentPackDisabledError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_error_detail(exc),
        ) from exc
    except TracecatNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_error_detail(exc),
        ) from exc
    except TracecatValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_error_detail(exc),
        ) from exc
