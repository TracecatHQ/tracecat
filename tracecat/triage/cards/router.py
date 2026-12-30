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
from tracecat.pagination import PageParams, PaginationError
from tracecat.triage.cards.service import HypothesisCardService
from tracecat.triage.constants import MITRE_TECHNIQUE_PATTERN
from tracecat.triage.enums import EvidenceLevel, HypothesisCardSource, MitreTactic
from tracecat.triage.mitre import list_mitre_catalog
from tracecat.triage.schemas import (
    HypothesisCardCreate,
    HypothesisCardPage,
    HypothesisCardRead,
    HypothesisCardUpdate,
    MitreCatalogRead,
)

router = APIRouter(prefix="/hypothesis-cards", tags=["hypothesis-cards"])


def _conflict(e: TracecatConflictError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={"message": str(e), **(e.detail or {})},
    )


@router.get("", response_model=HypothesisCardPage)
@require_scope("case:read")
async def list_hypothesis_cards(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    limit: Annotated[
        int,
        Query(ge=config.TRACECAT__LIMIT_MIN, le=config.TRACECAT__LIMIT_CURSOR_MAX),
    ] = config.TRACECAT__LIMIT_DEFAULT,
    cursor: Annotated[str | None, Query()] = None,
    search: Annotated[
        str | None,
        Query(max_length=255, description="Words to find in the title or description."),
    ] = None,
    mitre_tactic: Annotated[MitreTactic | None, Query()] = None,
    mitre_technique: Annotated[
        str | None,
        Query(pattern=MITRE_TECHNIQUE_PATTERN, description="Parent technique ID."),
    ] = None,
    level: Annotated[EvidenceLevel | None, Query()] = None,
    enabled: Annotated[bool | None, Query()] = None,
    source: Annotated[HypothesisCardSource | None, Query()] = None,
) -> HypothesisCardPage:
    """List the workspace's known-hypothesis cards."""
    try:
        return await HypothesisCardService(session, role=role).list_cards(
            page=PageParams(limit=limit, cursor=cursor),
            search=search,
            mitre_tactic=mitre_tactic,
            mitre_technique=mitre_technique,
            level=level,
            enabled=enabled,
            source=source,
        )
    except PaginationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=e.detail or str(e)
        ) from e


# Declared before ``/{card_id}`` so "mitre" is not parsed as a card ID.
@router.get("/mitre")
@require_scope("case:read")
async def list_mitre_attack(
    role: WorkspaceActorRouteRole,
    tactic: Annotated[MitreTactic | None, Query()] = None,
    search: Annotated[
        str | None,
        Query(max_length=255, description="Part of a technique ID or name."),
    ] = None,
) -> MitreCatalogRead:
    """List the MITRE ATT&CK Enterprise tactics and parent techniques."""
    return list_mitre_catalog(tactic=tactic, search=search)


@router.post("", status_code=status.HTTP_201_CREATED)
@require_scope("case:create")
async def create_hypothesis_card(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    params: HypothesisCardCreate,
) -> HypothesisCardRead:
    """Create a custom known-hypothesis card."""
    try:
        card = await HypothesisCardService(session, role=role).create_card(params)
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
        ) from e
    except TracecatConflictError as e:
        raise _conflict(e) from e
    return HypothesisCardRead.model_validate(card)


@router.get("/{card_id}")
@require_scope("case:read")
async def get_hypothesis_card(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    card_id: uuid.UUID,
) -> HypothesisCardRead:
    """Get a known-hypothesis card."""
    try:
        card = await HypothesisCardService(session, role=role).get_card(card_id)
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    return HypothesisCardRead.model_validate(card)


@router.patch("/{card_id}")
@require_scope("case:update")
async def update_hypothesis_card(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    card_id: uuid.UUID,
    params: HypothesisCardUpdate,
) -> HypothesisCardRead:
    """Update a known-hypothesis card.

    A built-in card can only be enabled or disabled; any other change fails
    with 409.
    """
    try:
        card = await HypothesisCardService(session, role=role).update_card(
            card_id, params
        )
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
        ) from e
    except TracecatConflictError as e:
        raise _conflict(e) from e
    return HypothesisCardRead.model_validate(card)


@router.delete("/{card_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_scope("case:delete")
async def delete_hypothesis_card(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    card_id: uuid.UUID,
) -> None:
    """Delete a custom known-hypothesis card. Built-in cards fail with 409."""
    try:
        await HypothesisCardService(session, role=role).delete_card(card_id)
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except TracecatConflictError as e:
        raise _conflict(e) from e
