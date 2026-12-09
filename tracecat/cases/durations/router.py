"""Router for case duration definition endpoints."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, status

from tracecat.auth.dependencies import WorkspaceActorRouteRole
from tracecat.authz.controls import require_scope
from tracecat.cases.durations.records import CaseDurationRecordsService
from tracecat.cases.durations.schemas import (
    CaseDurationCapabilities,
    CaseDurationCreate,
    CaseDurationDefinitionCreate,
    CaseDurationDefinitionRead,
    CaseDurationDefinitionUpdate,
    CaseDurationRead,
    CaseDurationUpdate,
)
from tracecat.cases.durations.service import (
    CaseDurationDefinitionService,
    CaseDurationService,
)
from tracecat.db.dependencies import AsyncDBSession
from tracecat.exceptions import (
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.logger import logger

router = APIRouter(tags=["case-durations"])
definitions_router = APIRouter(prefix="/case-durations", tags=["case-durations"])
durations_router = APIRouter(
    prefix="/cases/{case_id}/durations", tags=["case-durations"]
)


@definitions_router.get("", response_model=list[CaseDurationDefinitionRead])
@require_scope("case:read")
async def list_case_duration_definitions(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> list[CaseDurationDefinitionRead]:
    """List all case duration definitions for the active workspace."""
    service = CaseDurationDefinitionService(session=session, role=role)
    return await service.list_definitions()


# Before "/{duration_id}", which would otherwise match it.
@definitions_router.get("/capabilities", response_model=CaseDurationCapabilities)
@require_scope("case:read")
async def get_case_duration_capabilities(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> CaseDurationCapabilities:
    """What duration definitions this deployment can store.

    ``change_anchors`` is false until the upgrade finishes moving existing
    durations, about a day after upgrading.
    """
    service = CaseDurationDefinitionService(session=session, role=role)
    return await service.get_capabilities()


@definitions_router.get("/{duration_id}", response_model=CaseDurationDefinitionRead)
@require_scope("case:read")
async def get_case_duration_definition(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    duration_id: uuid.UUID,
) -> CaseDurationDefinitionRead:
    """Retrieve a single case duration definition."""
    service = CaseDurationDefinitionService(session=session, role=role)
    try:
        return await service.get_definition(duration_id)
    except TracecatNotFoundError as err:
        logger.warning(
            "Case duration definition not found",
            duration_id=str(duration_id),
            workspace_id=str(role.workspace_id),
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(err),
        ) from err


@definitions_router.post(
    "",
    response_model=CaseDurationDefinitionRead,
    status_code=status.HTTP_201_CREATED,
)
@require_scope("case:create")
async def create_case_duration_definition(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    params: CaseDurationDefinitionCreate,
) -> CaseDurationDefinitionRead:
    """Create a new case duration definition."""
    service = CaseDurationDefinitionService(session=session, role=role)
    try:
        return await service.create_definition(params)
    except TracecatValidationError as err:
        logger.warning(
            "Validation error creating case duration definition",
            error=str(err),
            workspace_id=str(role.workspace_id),
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(err),
        ) from err
    except Exception as err:  # pragma: no cover - unexpected failure
        logger.error(
            "Failed to create case duration definition",
            error=str(err),
            error_type=type(err).__name__,
            workspace_id=str(role.workspace_id),
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create case duration definition",
        ) from err


@definitions_router.patch("/{duration_id}", response_model=CaseDurationDefinitionRead)
@require_scope("case:update")
async def update_case_duration_definition(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    duration_id: uuid.UUID,
    params: CaseDurationDefinitionUpdate,
) -> CaseDurationDefinitionRead:
    """Update an existing case duration definition."""
    service = CaseDurationDefinitionService(session=session, role=role)
    try:
        return await service.update_definition(duration_id, params)
    except TracecatNotFoundError as err:
        logger.warning(
            "Case duration definition not found for update",
            duration_id=str(duration_id),
            workspace_id=str(role.workspace_id),
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(err),
        ) from err
    except TracecatValidationError as err:
        logger.warning(
            "Validation error updating case duration definition",
            duration_id=str(duration_id),
            error=str(err),
            workspace_id=str(role.workspace_id),
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(err),
        ) from err
    except Exception as err:  # pragma: no cover - unexpected failure
        logger.error(
            "Failed to update case duration definition",
            duration_id=str(duration_id),
            error=str(err),
            error_type=type(err).__name__,
            workspace_id=str(role.workspace_id),
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update case duration definition",
        ) from err


@definitions_router.delete(
    "/{duration_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None
)
@require_scope("case:delete")
async def delete_case_duration_definition(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    duration_id: uuid.UUID,
) -> None:
    """Delete a case duration definition."""
    service = CaseDurationDefinitionService(session=session, role=role)
    try:
        await service.delete_definition(duration_id)
    except TracecatNotFoundError as err:
        logger.warning(
            "Case duration definition not found for deletion",
            duration_id=str(duration_id),
            workspace_id=str(role.workspace_id),
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(err),
        ) from err


@durations_router.get("", response_model=list[CaseDurationRead])
@require_scope("case:read")
async def list_case_durations(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    case_id: uuid.UUID,
) -> list[CaseDurationRead]:
    """List a case's durations, computed from its events.

    A duration's ``id`` is the case's stored record ID for its definition, or
    the definition's ID when the case has no stored record. A record edited
    through the deprecated record endpoints shows its stored values until a
    later event of a type its definition's anchors use.
    """
    service = CaseDurationService(session=session, role=role)
    try:
        return await service.list_durations(case_id)
    except TracecatNotFoundError as err:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(err),
        ) from err


@durations_router.get("/{duration_id}", response_model=CaseDurationRead)
@require_scope("case:read")
async def get_case_duration(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    case_id: uuid.UUID,
    duration_id: uuid.UUID,
) -> CaseDurationRead:
    """Get one of a case's durations, computed from its events.

    ``duration_id`` is a stored record ID, as list returns it, or a duration
    definition's ID.
    """
    service = CaseDurationService(session=session, role=role)
    try:
        return await service.get_duration(case_id, duration_id)
    except TracecatNotFoundError as err:
        logger.warning(
            "Case duration not found",
            case_id=str(case_id),
            duration_id=str(duration_id),
            workspace_id=str(role.workspace_id),
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(err),
        ) from err


@durations_router.post(
    "",
    response_model=CaseDurationRead,
    status_code=status.HTTP_201_CREATED,
    deprecated=True,
)
@require_scope("case:create")
async def create_case_duration(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    case_id: uuid.UUID,
    params: CaseDurationCreate,
) -> CaseDurationRead:
    """Deprecated, with no replacement: store a case duration record.

    Durations are computed from case events when read. A record edited here
    shows its stored values, under its own ID, until a later event of a type
    its definition's anchors use; after that, reads show the computed values.
    """
    service = CaseDurationRecordsService(session=session, role=role)
    try:
        return await service.create_duration(case_id, params)
    except TracecatValidationError as err:
        logger.warning(
            "Validation error creating case duration",
            case_id=str(case_id),
            error=str(err),
            workspace_id=str(role.workspace_id),
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(err),
        ) from err
    except TracecatNotFoundError as err:
        logger.warning(
            "Case or definition not found during duration creation",
            case_id=str(case_id),
            error=str(err),
            workspace_id=str(role.workspace_id),
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(err),
        ) from err


@durations_router.patch(
    "/{duration_id}", response_model=CaseDurationRead, deprecated=True
)
@require_scope("case:update")
async def update_case_duration(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    case_id: uuid.UUID,
    duration_id: uuid.UUID,
    params: CaseDurationUpdate,
) -> CaseDurationRead:
    """Deprecated, with no replacement: edit a stored case duration record.

    ``duration_id`` is the record's ID, or a definition's ID, which finds the
    case's stored record for that definition; with no such record, 404.

    Durations are computed from case events when read. A record edited here
    shows its stored values, under its own ID, until a later event of a type
    its definition's anchors use; after that, reads show the computed values.
    """
    service = CaseDurationRecordsService(session=session, role=role)
    try:
        return await service.update_duration(case_id, duration_id, params)
    except TracecatNotFoundError as err:
        logger.warning(
            "Case duration not found for update",
            case_id=str(case_id),
            duration_id=str(duration_id),
            workspace_id=str(role.workspace_id),
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(err),
        ) from err
    except TracecatValidationError as err:
        logger.warning(
            "Validation error updating case duration",
            case_id=str(case_id),
            duration_id=str(duration_id),
            error=str(err),
            workspace_id=str(role.workspace_id),
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(err),
        ) from err


@durations_router.delete(
    "/{duration_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
    deprecated=True,
)
@require_scope("case:delete")
async def delete_case_duration(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    case_id: uuid.UUID,
    duration_id: uuid.UUID,
) -> None:
    """Deprecated, with no replacement: delete a stored case duration record.

    ``duration_id`` is the record's ID, or a definition's ID, which finds the
    case's stored record for that definition; with no such record, 404.

    Durations are computed from case events when read. After a delete here,
    reads leave that duration out until a later event of a type its
    definition's anchors use; after that, reads show the computed value under
    the definition's ID until the stored record is written again.
    """
    service = CaseDurationRecordsService(session=session, role=role)
    try:
        await service.delete_duration(case_id, duration_id)
    except TracecatNotFoundError as err:
        logger.warning(
            "Case duration not found for deletion",
            case_id=str(case_id),
            duration_id=str(duration_id),
            workspace_id=str(role.workspace_id),
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(err),
        ) from err


router.include_router(definitions_router)
router.include_router(durations_router)
