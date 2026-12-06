"""Routes for the builtin bundle."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, status

from tracecat.auth.dependencies import WorkspaceActorRouteRole
from tracecat.authz.controls import require_scope
from tracecat.builtin_bundle.schemas import BuiltinBundleRead
from tracecat.builtin_bundle.service import (
    BuiltinBundleDisabledError,
    BuiltinBundleService,
)
from tracecat.db.dependencies import AsyncDBSession
from tracecat.exceptions import (
    TracecatAuthorizationError,
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)

router = APIRouter(prefix="/builtin-bundle", tags=["builtin-bundle"])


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


@router.get("", response_model=BuiltinBundleRead)
@require_scope("agent:read")
async def get_builtin_bundle(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> BuiltinBundleRead:
    """Return the builtin bundle with every status computed for this workspace.

    On single-tenant (OSS) deployments, auto-installs the bundle once on an
    untouched workspace when the caller has create scopes.
    """
    svc = BuiltinBundleService(session, role=role)
    await svc.ensure_auto_installed()
    return await svc.get_status()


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
    except BuiltinBundleDisabledError as exc:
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
