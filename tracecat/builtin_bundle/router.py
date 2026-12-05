"""Routes for the builtin bundle."""

from __future__ import annotations

from fastapi import APIRouter, status

from tracecat.auth.dependencies import WorkspaceActorRouteRole
from tracecat.authz.controls import require_scope
from tracecat.builtin_bundle.schemas import BuiltinBundleRead
from tracecat.builtin_bundle.service import BuiltinBundleService
from tracecat.db.dependencies import AsyncDBSession

router = APIRouter(prefix="/builtin-bundle", tags=["builtin-bundle"])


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
    return await BuiltinBundleService(session, role=role).install()
