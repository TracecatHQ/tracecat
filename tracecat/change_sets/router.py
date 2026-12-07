"""Overrides API: people's direct changes that replaced an agent's or a workflow's."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse

from tracecat import config
from tracecat.auth.dependencies import WorkspaceActorRouteRole
from tracecat.authz.controls import require_scope
from tracecat.change_sets.overrides import (
    OverridesService,
    export_override_records,
)
from tracecat.change_sets.schemas import OverrideListRead, OverrideRecord
from tracecat.change_sets.types import OverrideExportCutOff, OverrideFilters
from tracecat.db.dependencies import AsyncDBSession, ReleaseRequestSession
from tracecat.exceptions import TracecatValidationError
from tracecat.pagination import PageParams
from tracecat.tables.common import coerce_optional_to_utc_datetime

router = APIRouter(prefix="/overrides", tags=["overrides"])


def override_filters(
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
) -> OverrideFilters:
    """The filters the overrides list and export share."""
    return OverrideFilters(
        case_id=case_id,
        table_id=table_id,
        row_id=row_id,
        agent_preset_version_id=agent_preset_version_id,
        since=coerce_optional_to_utc_datetime(since),
        until=coerce_optional_to_utc_datetime(until),
    )


OverrideFiltersDep = Annotated[OverrideFilters, Depends(override_filters)]


@router.get("")
@require_scope("case:read", "table:read", require_all=False)
async def list_overrides(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    filters: OverrideFiltersDep,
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
            filters, PageParams(limit=limit, cursor=cursor)
        )
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
        ) from e


@router.get(
    "/export",
    response_class=StreamingResponse,
    # The export reads each page in its own short session. The request
    # session is only used by auth, so return its connection to the pool
    # before the stream starts.
    dependencies=[ReleaseRequestSession],
    responses={
        200: {
            "content": {"application/x-ndjson": {}},
            "description": (
                "One OverrideRecord JSON object per line, newest first. An "
                'export cut short ends with {"_export": {"complete": false, '
                '"next_cursor": "..."}}; a complete one has no such line.'
            ),
        }
    },
)
@require_scope("case:read", "table:read", require_all=False)
async def export_overrides(
    role: WorkspaceActorRouteRole,
    filters: OverrideFiltersDep,
    cursor: str | None = Query(
        None,
        max_length=8192,
        description=(
            "Resume an export cut short: the next_cursor of its last line. "
            "Pass the same filters."
        ),
    ),
) -> StreamingResponse:
    """Export overrides as NDJSON for feedback and evaluation datasets.

    Streams one ``OverrideRecord`` per line, newest first: the value before
    the agent's change, the agent's value, the person's value, and the agent
    preset, session, tool call and run behind it. Takes the same filters and
    scopes as ``GET /overrides``.

    A complete export ends after its last record. An export cut short (after
    50,000 records, or when reading a later page fails) ends with one more
    line, ``{"_export": {"complete": false, "next_cursor": "..."}}``. To read
    the rest, call again with the same filters and ``cursor`` set to
    ``next_cursor``.
    """
    # Each page opens its own session, so the stream holds no connection
    # while the client reads.
    records = export_override_records(role, filters, cursor)
    try:
        # Read the first page now, so bad filters, a missing scope or a cursor
        # from other filters fail with a status code instead of a stream.
        first = await anext(records, None)
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
        ) from e
    return StreamingResponse(_ndjson(first, records), media_type="application/x-ndjson")


async def _ndjson(
    first: OverrideRecord | OverrideExportCutOff | None,
    rest: AsyncIterator[OverrideRecord | OverrideExportCutOff],
) -> AsyncIterator[bytes]:
    """Each record as a JSON line, and a cut-off as the closing ``_export`` line."""
    if first is None:
        return
    yield _line(first)
    async for item in rest:
        yield _line(item)


def _line(item: OverrideRecord | OverrideExportCutOff) -> bytes:
    match item:
        case OverrideRecord():
            return item.model_dump_json().encode() + b"\n"
        case OverrideExportCutOff(next_cursor=next_cursor):
            trailer = {"complete": False, "next_cursor": next_cursor}
            return json.dumps({"_export": trailer}).encode() + b"\n"
