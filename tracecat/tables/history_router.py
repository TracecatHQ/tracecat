"""Public table history: schema changes, a row's recorded changes and past state."""

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, status

from tracecat import config
from tracecat.auth.dependencies import WorkspaceActorRouteRole
from tracecat.authz.controls import require_scope
from tracecat.db.dependencies import AsyncDBSession
from tracecat.exceptions import TracecatConflictError, TracecatNotFoundError
from tracecat.identifiers import TableID
from tracecat.pagination import PageParams, PaginationError
from tracecat.tables.row_history import TableRowHistoryService
from tracecat.tables.schema_events import TableSchemaEventsService
from tracecat.tables.schemas import (
    TableRowHistoryRead,
    TableRowStateRead,
    TableSchemaEventsRead,
)

router = APIRouter(prefix="/{table_id}", tags=["tables"])


@router.get("/schema-events")
@require_scope("table:read")
async def list_table_schema_events(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    table_id: TableID,
    limit: int = Query(
        config.TRACECAT__LIMIT_DEFAULT,
        ge=config.TRACECAT__LIMIT_MIN,
        le=config.TRACECAT__LIMIT_CURSOR_MAX,
        description="Maximum items per page",
    ),
    cursor: str | None = Query(
        None, max_length=8192, description="Cursor for pagination"
    ),
) -> TableSchemaEventsRead:
    """List a table's schema changes, newest first, with who made each.

    Covers the table and its columns being created, changed (including
    renames, type changes and unique indexes) or deleted. Row values are
    never recorded. A deleted table's history stays readable by its ID.
    """
    service = TableSchemaEventsService(session, role=role)
    try:
        return await service.list_events(
            table_id, PageParams(limit=limit, cursor=cursor)
        )
    except PaginationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=e.detail or str(e)
        ) from e


@router.get("/rows/{row_id}/history")
@require_scope("table:read")
async def list_row_history(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    table_id: TableID,
    row_id: UUID,
    limit: int = Query(
        config.TRACECAT__LIMIT_DEFAULT,
        ge=config.TRACECAT__LIMIT_MIN,
        le=config.TRACECAT__LIMIT_CURSOR_MAX,
        description="Maximum items per page",
    ),
    cursor: str | None = Query(
        None, max_length=8192, description="Cursor for pagination"
    ),
) -> TableRowHistoryRead:
    """List a row's recorded changes, newest first.

    Works for deleted rows and for rows of deleted tables, by ID, while
    retention keeps their history.
    """
    service = TableRowHistoryService(session, role=role)
    try:
        return await service.list_row_history(
            table_id, row_id, PageParams(limit=limit, cursor=cursor)
        )
    except PaginationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=e.detail or str(e)
        ) from e


@router.get("/rows/{row_id}/state")
@require_scope("table:read")
async def get_row_state(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    table_id: TableID,
    row_id: UUID,
    at: datetime | None = Query(
        None,
        description=(
            "The moment to rebuild the row at (ISO 8601). Defaults to now; a "
            "time without a zone is UTC."
        ),
    ),
) -> TableRowStateRead:
    """Rebuild a row as it was at a moment from its history.

    Starts from the row's latest insert up to ``at`` and applies each later
    update. A row deleted by then reads as ``deleted`` with its last values.
    Works for deleted rows and for rows of deleted tables, by ID, while
    retention keeps their history.

    Returns 404 when the row has no history or was inserted after ``at``, and
    409 when it can't be rebuilt: its insert isn't in its history (the row
    predates history, history was off for the table, or retention removed
    it), or a column was added, dropped, renamed or retyped, the table's
    history setting changed, or the table was deleted between its insert and
    ``at``, which row history doesn't record.
    """
    service = TableRowHistoryService(session, role=role)
    try:
        return await service.row_state_at(table_id, row_id, at)
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except TracecatConflictError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e
