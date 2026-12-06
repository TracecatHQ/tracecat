"""Routes for the builtin bundle."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, status

from tracecat.auth.dependencies import WorkspaceActorRouteRole
from tracecat.authz.controls import require_scope
from tracecat.builtin_bundle.schemas import BuiltinBundleRead
from tracecat.builtin_bundle.service import BuiltinBundleService
from tracecat.db.dependencies import AsyncDBSession
from tracecat.exceptions import (
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)

router = APIRouter(prefix="/builtin-bundle", tags=["builtin-bundle"])


def _error_detail(
    exc: TracecatValidationError | TracecatConflictError | TracecatNotFoundError,
) -> str | dict[str, object]:
    detail = exc.detail if exc.detail is not None else str(exc)
    if isinstance(detail, dict) and "message" not in detail:
        return {**detail, "message": str(exc)}
    return detail


@router.get("", response_model=BuiltinBundleRead)
@require_scope("agent:read")
async def get_builtin_bundle(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> BuiltinBundleRead:
    """Return the builtin bundle with every status computed for this workspace."""
    return await BuiltinBundleService(session, role=role).get_status()


@router.post(
    "/installation",
    response_model=BuiltinBundleRead,
    status_code=status.HTTP_201_CREATED,
)
@require_scope("agent:create")
async def install_builtin_bundle(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> BuiltinBundleRead:
    """Install the builtin resources that don't exist yet. Idempotent."""
    try:
        return await BuiltinBundleService(session, role=role).install()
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
