"""REST API for case export and import jobs."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request, Response, status

from tracecat import config
from tracecat.auth.dependencies import WorkspaceActorRouteRole
from tracecat.auth.schemas import ScopeDeniedResponse
from tracecat.authz.controls import require_scope
from tracecat.db.dependencies import AsyncDBSession
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.pagination import Page, PageParams, PaginationError
from tracecat_ee.cases.transfer.schemas import (
    CaseExportDownload,
    CaseExportJobCreate,
    CaseExportJobRead,
    CaseImportJobCreate,
    CaseImportJobRead,
    CaseImportUploadRead,
    CaseTransferError,
)
from tracecat_ee.cases.transfer.service import CaseTransferService
from tracecat_ee.cases.transfer.types import TransferConflictError, TransferStartError

router = APIRouter(
    prefix="/cases",
    tags=["cases"],
    responses={
        403: {"model": ScopeDeniedResponse | CaseTransferError},
        404: {"model": CaseTransferError},
    },
)

Limit = Annotated[
    int, Query(ge=config.TRACECAT__LIMIT_MIN, le=config.TRACECAT__LIMIT_CURSOR_MAX)
]
Cursor = Annotated[str | None, Query(max_length=8192)]
_ERRORS: dict[int | str, dict[str, Any]] = {
    code: {"model": CaseTransferError} for code in (409, 503)
}


def _page(limit: int, cursor: str | None) -> PageParams:
    return PageParams(limit=limit, cursor=cursor)


@router.post("/export-jobs", status_code=status.HTTP_202_ACCEPTED, responses=_ERRORS)
@require_scope("case:export")
async def create_case_export_job(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    params: CaseExportJobCreate,
    response: Response,
) -> CaseExportJobRead:
    """Start exporting cases to a bundle in the background."""
    try:
        job = await CaseTransferService(session, role).create_export(params)
    except TransferConflictError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except TransferStartError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    response.headers["Location"] = f"/cases/export-jobs/{job.id}"
    return job


@router.get("/export-jobs", responses={400: {"model": CaseTransferError}})
@require_scope("case:export")
async def list_case_export_jobs(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    limit: Limit = config.TRACECAT__LIMIT_DEFAULT,
    cursor: Cursor = None,
) -> Page[CaseExportJobRead]:
    """List the workspace's case export jobs, newest first."""
    try:
        return await CaseTransferService(session, role).list_exports(
            _page(limit, cursor)
        )
    except PaginationError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid cursor") from exc


@router.get("/export-jobs/{job_id}")
@require_scope("case:export")
async def get_case_export_job(
    *, role: WorkspaceActorRouteRole, session: AsyncDBSession, job_id: uuid.UUID
) -> CaseExportJobRead:
    """Poll one case export job."""
    try:
        return await CaseTransferService(session, role).get_export(job_id)
    except TracecatNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Job not found") from exc


@router.get("/export-jobs/{job_id}/download", responses={409: _ERRORS[409]})
@require_scope("case:export")
async def get_case_export_download(
    *, role: WorkspaceActorRouteRole, session: AsyncDBSession, job_id: uuid.UUID
) -> CaseExportDownload:
    """Get a short-lived link to a finished bundle. Each call is audit-logged."""
    try:
        return await CaseTransferService(session, role).download_export(job_id)
    except TracecatNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Job not found") from exc
    except TransferConflictError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc


@router.post(
    "/import-uploads",
    status_code=status.HTTP_201_CREATED,
    responses={400: {"model": CaseTransferError}},
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/zip": {"schema": {"type": "string", "format": "binary"}}
            },
        }
    },
)
@require_scope("case:import")
async def upload_case_import_bundle(
    *, role: WorkspaceActorRouteRole, session: AsyncDBSession, request: Request
) -> CaseImportUploadRead:
    """Upload a bundle as the raw request body; it is stored, not parsed, here."""
    try:
        return await CaseTransferService(session, role).store_upload(request.stream())
    except TracecatValidationError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc


@router.post("/import-jobs", status_code=status.HTTP_202_ACCEPTED, responses=_ERRORS)
@require_scope("case:import")
async def create_case_import_job(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    params: CaseImportJobCreate,
    response: Response,
) -> CaseImportJobRead:
    """Start a dry run or an import of an uploaded bundle in the background."""
    try:
        job = await CaseTransferService(session, role).create_import(params)
    except TracecatNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Upload not found") from exc
    except TransferConflictError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except TransferStartError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    response.headers["Location"] = f"/cases/import-jobs/{job.id}"
    return job


@router.get("/import-jobs", responses={400: {"model": CaseTransferError}})
@require_scope("case:import")
async def list_case_import_jobs(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    limit: Limit = config.TRACECAT__LIMIT_DEFAULT,
    cursor: Cursor = None,
) -> Page[CaseImportJobRead]:
    """List the workspace's case import jobs, newest first."""
    try:
        return await CaseTransferService(session, role).list_imports(
            _page(limit, cursor)
        )
    except PaginationError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid cursor") from exc


@router.get("/import-jobs/{job_id}")
@require_scope("case:import")
async def get_case_import_job(
    *, role: WorkspaceActorRouteRole, session: AsyncDBSession, job_id: uuid.UUID
) -> CaseImportJobRead:
    """Poll one case import job, including its migration log once finished."""
    try:
        return await CaseTransferService(session, role).get_import(job_id)
    except TracecatNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Job not found") from exc


@router.delete(
    "/import-jobs/{job_id}/cases",
    status_code=status.HTTP_202_ACCEPTED,
    responses=_ERRORS,
)
@require_scope("case:import", "case:delete")
async def undo_case_import_job(
    *, role: WorkspaceActorRouteRole, session: AsyncDBSession, job_id: uuid.UUID
) -> CaseImportJobRead:
    """Delete every case an import created, in the background."""
    try:
        return await CaseTransferService(session, role).undo_import(job_id)
    except TracecatNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Job not found") from exc
    except TransferConflictError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except TransferStartError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
