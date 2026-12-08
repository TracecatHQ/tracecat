"""Overrides API: people's direct changes that replaced an agent's or a workflow's."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, status

from tracecat import config
from tracecat.auth.dependencies import WorkspaceActorRouteRole
from tracecat.authz.controls import require_scope
from tracecat.change_sets.overrides import OverridesService
from tracecat.change_sets.schemas import OverrideListRead
from tracecat.change_sets.types import OverrideFilters
from tracecat.db.dependencies import AsyncDBSession
from tracecat.exceptions import TracecatValidationError
from tracecat.pagination import PageParams
from tracecat.tables.common import coerce_optional_to_utc_datetime

router = APIRouter(prefix="/overrides", tags=["overrides"])


@router.get("")
@require_scope("case:read", "table:read", require_all=False)
async def list_overrides(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    case_id: UUID | None = Query(
        None, description="Only this case's overrides. Needs case:read."
    ),
    table_id: UUID | None = Query(
        None, description="Only this table's row overrides. Needs table:read."
    ),
    row_id: UUID | None = Query(
        None, description="Only this row's overrides. Needs table_id."
    ),
    agent_preset_version_id: UUID | None = Query(
        None,
        description="Only overrides of changes an agent made with this preset version.",
    ),
    since: datetime | None = Query(
        None,
        description="Only overrides made at or after this time. UTC if it has no zone.",
    ),
    until: datetime | None = Query(
        None,
        description="Only overrides made before this time. UTC if it has no zone.",
    ),
    limit: int = Query(
        config.TRACECAT__LIMIT_DEFAULT,
        ge=config.TRACECAT__LIMIT_MIN,
        le=config.TRACECAT__LIMIT_CURSOR_MAX,
        description="Maximum items per page",
    ),
    cursor: str | None = Query(
        None, max_length=8192, description="Cursor for pagination"
    ),
) -> OverrideListRead:
    """List overrides, newest first.

    An override is a person's direct change (not through a workflow or an MCP
    client) to a case field or table row value that an agent or a workflow
    set. Case overrides need case:read and table row overrides table:read.
    Without one, that kind is left out of an unfiltered list, and filtering
    by case_id or table_id without its scope returns 403.
    """
    service = OverridesService(session, role=role)
    try:
        return await service.list_overrides(
            OverrideFilters(
                case_id=case_id,
                table_id=table_id,
                row_id=row_id,
                agent_preset_version_id=agent_preset_version_id,
                since=coerce_optional_to_utc_datetime(since),
                until=coerce_optional_to_utc_datetime(until),
            ),
            PageParams(limit=limit, cursor=cursor),
        )
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
        ) from e
