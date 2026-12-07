"""Public table history: schema changes and a row's recorded changes."""

from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, status

from tracecat import config
from tracecat.auth.dependencies import WorkspaceActorRouteRole
from tracecat.authz.controls import require_scope
from tracecat.db.dependencies import AsyncDBSession
from tracecat.identifiers import TableID
from tracecat.pagination import PageParams, PaginationError
from tracecat.tables.row_history import TableRowHistoryService
from tracecat.tables.schema_events import TableSchemaEventsService
from tracecat.tables.schemas import TableRowHistoryRead, TableSchemaEventsRead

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
