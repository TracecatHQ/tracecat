"""REST routes for workspace knowledge."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status

from tracecat import config
from tracecat.auth.dependencies import WorkspaceActorRouteRole
from tracecat.authz.controls import require_scope
from tracecat.db.dependencies import AsyncDBSession
from tracecat.exceptions import (
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.knowledge.constants import ATTACK_TECHNIQUE_ID_PATTERN
from tracecat.knowledge.enums import (
    KnowledgeKind,
    KnowledgeLevel,
    KnowledgeSignal,
    KnowledgeSource,
    KnowledgeStatus,
)
from tracecat.knowledge.schemas import (
    KnowledgeEntryCasePage,
    KnowledgeEntryCreate,
    KnowledgeEntryPage,
    KnowledgeEntryRead,
    KnowledgeEntryUpdate,
)
from tracecat.knowledge.service import KnowledgeService
from tracecat.pagination import PageParams, PaginationError
from tracecat.triage.enums import MitreTactic

router = APIRouter(prefix="/knowledge", tags=["knowledge"])


def _conflict(e: TracecatConflictError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={"message": str(e), **(e.detail or {})},
    )


@router.get("", response_model=KnowledgeEntryPage)
@require_scope("knowledge:read")
async def list_knowledge_entries(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    limit: Annotated[
        int,
        Query(ge=config.TRACECAT__LIMIT_MIN, le=config.TRACECAT__LIMIT_CURSOR_MAX),
    ] = config.TRACECAT__LIMIT_DEFAULT,
    cursor: Annotated[str | None, Query()] = None,
    search: Annotated[
        str | None,
        Query(
            max_length=255,
            description=(
                "Words to find in the title, body or alternatives, or an "
                "entity value to match exactly."
            ),
        ),
    ] = None,
    technique: Annotated[
        str | None,
        Query(
            pattern=ATTACK_TECHNIQUE_ID_PATTERN,
            description=(
                "ATT&CK technique ID in `classification.attack`. A parent ID "
                "such as `T1059` also matches its sub-techniques."
            ),
        ),
    ] = None,
    tactic: Annotated[
        MitreTactic | None,
        Query(description="ATT&CK tactic, derived from `classification.attack`."),
    ] = None,
    kind: Annotated[KnowledgeKind | None, Query()] = None,
    signal: Annotated[KnowledgeSignal | None, Query()] = None,
    level: Annotated[KnowledgeLevel | None, Query()] = None,
    source: Annotated[KnowledgeSource | None, Query()] = None,
    entry_status: Annotated[KnowledgeStatus | None, Query(alias="status")] = None,
) -> KnowledgeEntryPage:
    """List the workspace's knowledge entries."""
    try:
        return await KnowledgeService(session, role=role).list_entries(
            page=PageParams(limit=limit, cursor=cursor),
            search=search,
            technique=technique,
            tactic=tactic,
            kind=kind,
            signal=signal,
            level=level,
            source=source,
            status=entry_status,
        )
    except PaginationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=e.detail or str(e)
        ) from e


@router.post("", status_code=status.HTTP_201_CREATED)
@require_scope("knowledge:create")
async def create_knowledge_entry(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    params: KnowledgeEntryCreate,
) -> KnowledgeEntryRead:
    """Create a custom knowledge entry.

    `warnings` in the response lists prompt-injection patterns found in the
    text; the entry is saved either way.
    """
    service = KnowledgeService(session, role=role)
    try:
        entry = await service.create_entry(params)
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
        ) from e
    except TracecatConflictError as e:
        raise _conflict(e) from e
    return await service.read_entry(entry)


@router.get("/{entry_id}")
@require_scope("knowledge:read")
async def get_knowledge_entry(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    entry_id: uuid.UUID,
) -> KnowledgeEntryRead:
    """Get a knowledge entry."""
    service = KnowledgeService(session, role=role)
    try:
        entry = await service.get_entry(entry_id)
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    return await service.read_entry(entry)


@router.get("/{entry_id}/cases")
@require_scope("knowledge:read", "case:read")
async def list_knowledge_entry_cases(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    entry_id: uuid.UUID,
    limit: Annotated[
        int,
        Query(ge=config.TRACECAT__LIMIT_MIN, le=config.TRACECAT__LIMIT_CURSOR_MAX),
    ] = config.TRACECAT__LIMIT_DEFAULT,
    cursor: Annotated[str | None, Query()] = None,
) -> KnowledgeEntryCasePage:
    """List the cases whose triage followed a knowledge entry."""
    try:
        return await KnowledgeService(session, role=role).list_entry_cases(
            entry_id, page=PageParams(limit=limit, cursor=cursor)
        )
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except PaginationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=e.detail or str(e)
        ) from e


@router.patch("/{entry_id}")
@require_scope("knowledge:update")
async def update_knowledge_entry(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    entry_id: uuid.UUID,
    params: KnowledgeEntryUpdate,
) -> KnowledgeEntryRead:
    """Update a custom knowledge entry. Built-in entries are read-only (409).

    `warnings` in the response lists prompt-injection patterns found in the
    text; the entry is saved either way.
    """
    service = KnowledgeService(session, role=role)
    try:
        entry = await service.update_entry(entry_id, params)
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
        ) from e
    except TracecatConflictError as e:
        raise _conflict(e) from e
    return await service.read_entry(entry)


@router.delete("/{entry_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_scope("knowledge:delete")
async def delete_knowledge_entry(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    entry_id: uuid.UUID,
) -> None:
    """Delete a custom knowledge entry. Built-in entries are read-only (409)."""
    try:
        await KnowledgeService(session, role=role).delete_entry(entry_id)
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except TracecatConflictError as e:
        raise _conflict(e) from e
