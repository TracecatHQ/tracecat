"""Case type routes for registry actions running in the executor.

They mirror the public routes in ``tracecat.case_types.router``; the service
enforces the ``case_addons`` entitlement and scopes.
"""

from typing import Annotated

from fastapi import APIRouter, Query, status

from tracecat import config
from tracecat.auth.dependencies import ExecutorWorkspaceRole
from tracecat.case_types.router import run_service_call
from tracecat.case_types.schemas import (
    CaseTypeCreate,
    CaseTypePreviewCreate,
    CaseTypePreviewRead,
    CaseTypeRead,
    CaseTypeReadMinimal,
    CaseTypeUpdate,
)
from tracecat.case_types.service import CaseTypesService
from tracecat.db.dependencies import AsyncDBSession
from tracecat.pagination import Page, PageParams

router = APIRouter(
    prefix="/internal/case-types",
    tags=["internal-case-types"],
    include_in_schema=False,
)


@router.get("")
async def list_case_types(
    *,
    role: ExecutorWorkspaceRole,
    session: AsyncDBSession,
    search: str | None = Query(default=None),
    limit: int = Query(
        default=config.TRACECAT__LIMIT_DEFAULT,
        ge=config.TRACECAT__LIMIT_MIN,
        le=config.TRACECAT__LIMIT_CURSOR_MAX,
    ),
    cursor: str | None = Query(default=None),
) -> Page[CaseTypeReadMinimal]:
    service = CaseTypesService(session, role)
    return await run_service_call(
        service.list_case_types(
            page=PageParams(limit=limit, cursor=cursor), search=search
        )
    )


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_case_type(
    *, role: ExecutorWorkspaceRole, session: AsyncDBSession, params: CaseTypeCreate
) -> CaseTypeRead:
    return await run_service_call(
        CaseTypesService(session, role).create_case_type(params)
    )


@router.post("/previews")
async def create_case_type_preview(
    *,
    role: ExecutorWorkspaceRole,
    session: AsyncDBSession,
    params: CaseTypePreviewCreate,
) -> CaseTypePreviewRead:
    return await run_service_call(CaseTypesService(session, role).preview(params))


@router.get("/{name}")
async def get_case_type(
    *,
    role: ExecutorWorkspaceRole,
    session: AsyncDBSession,
    name: str,
    version: Annotated[int | None, Query(ge=1)] = None,
) -> CaseTypeRead:
    return await run_service_call(
        CaseTypesService(session, role).get_case_type(name, version)
    )


@router.patch("/{name}")
async def update_case_type(
    *,
    role: ExecutorWorkspaceRole,
    session: AsyncDBSession,
    name: str,
    params: CaseTypeUpdate,
) -> CaseTypeRead:
    return await run_service_call(
        CaseTypesService(session, role).update_case_type(name, params)
    )
