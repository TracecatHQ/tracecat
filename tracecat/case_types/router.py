from __future__ import annotations

from collections.abc import Awaitable
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status

from tracecat import config
from tracecat.auth.dependencies import WorkspaceActorRouteRole
from tracecat.authz.controls import require_scope
from tracecat.case_types.schemas import (
    CaseTypeCreate,
    CaseTypeDuplicateCreate,
    CaseTypePreviewCreate,
    CaseTypePreviewRead,
    CaseTypeRead,
    CaseTypeReadMinimal,
    CaseTypeUpdate,
)
from tracecat.case_types.service import CaseTypesService
from tracecat.db.dependencies import AsyncDBSession
from tracecat.exceptions import (
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.pagination import Page, PageParams, PaginationError

router = APIRouter(prefix="/case-types", tags=["case-types"])


def _conflict(e: TracecatConflictError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={"message": str(e), **(e.detail or {})},
    )


async def run_service_call[T](call: Awaitable[T]) -> T:
    """Await a case types service call, mapping its errors to HTTP errors."""
    try:
        return await call
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=e.detail or str(e)
        ) from e
    except TracecatConflictError as e:
        raise _conflict(e) from e


@router.get("", response_model=Page[CaseTypeReadMinimal])
@require_scope("case:read")
async def list_case_types(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    limit: Annotated[
        int,
        Query(ge=config.TRACECAT__LIMIT_MIN, le=config.TRACECAT__LIMIT_CURSOR_MAX),
    ] = config.TRACECAT__LIMIT_DEFAULT,
    cursor: Annotated[str | None, Query()] = None,
    search: Annotated[str | None, Query(max_length=255)] = None,
) -> Page[CaseTypeReadMinimal]:
    """List the workspace's case types. The built-in default type is not listed."""
    try:
        return await CaseTypesService(session, role=role).list_case_types(
            page=PageParams(limit=limit, cursor=cursor), search=search
        )
    except PaginationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=e.detail or str(e)
        ) from e


@router.post("", status_code=status.HTTP_201_CREATED)
@require_scope("case:create")
async def create_case_type(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    params: CaseTypeCreate,
) -> CaseTypeRead:
    """Create a case type at version 1."""
    try:
        return await CaseTypesService(session, role=role).create_case_type(params)
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
        ) from e
    except TracecatConflictError as e:
        raise _conflict(e) from e


@router.post("/previews")
@require_scope("case:read")
async def create_case_type_preview(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    params: CaseTypePreviewCreate,
) -> CaseTypePreviewRead:
    """Render a saved case type or an unsaved definition. Nothing is stored.

    With `case_id` the expressions take that case's values; without it each
    renders as a `{name}` placeholder.
    """
    try:
        return await CaseTypesService(session, role=role).preview(params)
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e


@router.get("/{ref}")
@require_scope("case:read")
async def get_case_type(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    ref: str,
    version: Annotated[int | None, Query(ge=1)] = None,
) -> CaseTypeRead:
    """Get a case type version, latest by default, with its eligible fields.

    `default` returns the built-in default type, which allows every field.
    """
    try:
        return await CaseTypesService(session, role=role).get_case_type(ref, version)
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e


@router.patch("/{ref}")
@require_scope("case:update")
async def update_case_type(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    ref: str,
    params: CaseTypeUpdate,
) -> CaseTypeRead:
    """Update a case type. A changed definition is saved as a new version.

    Cases keep the version they were created with.
    """
    try:
        return await CaseTypesService(session, role=role).update_case_type(ref, params)
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
        ) from e


@router.post("/{ref}/duplicates", status_code=status.HTTP_201_CREATED)
@require_scope("case:create")
async def create_case_type_duplicate(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    ref: str,
    params: CaseTypeDuplicateCreate,
) -> CaseTypeRead:
    """Create a case type at version 1 from another type's latest version.

    The description, icon, icon color and definition are copied.
    """
    try:
        return await CaseTypesService(session, role=role).duplicate_case_type(
            ref, params
        )
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
        ) from e
    except TracecatConflictError as e:
        raise _conflict(e) from e


@router.delete("/{ref}", status_code=status.HTTP_204_NO_CONTENT)
@require_scope("case:delete")
async def delete_case_type(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    ref: str,
) -> None:
    """Delete a case type. Fails with 409 while any case has the type."""
    try:
        await CaseTypesService(session, role=role).delete_case_type(ref)
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except TracecatConflictError as e:
        raise _conflict(e) from e
