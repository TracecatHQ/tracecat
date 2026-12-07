import csv
from io import StringIO
from typing import Any, Literal, cast
from uuid import UUID

import orjson
from asyncpg import DuplicateColumnError, DuplicateTableError
from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    UploadFile,
    status,
)
from fastapi.responses import StreamingResponse
from sqlalchemy.exc import DBAPIError, ProgrammingError

from tracecat import config
from tracecat.auth.dependencies import WorkspaceActorRouteRole
from tracecat.authz.controls import require_scope
from tracecat.db.dependencies import AsyncDBSession
from tracecat.db.models import TableColumn
from tracecat.exceptions import (
    TracecatConflictError,
    TracecatImportError,
    TracecatNotFoundError,
)
from tracecat.identifiers import TableColumnID, TableID
from tracecat.logger import logger
from tracecat.pagination import (
    CursorPaginatedResponse,
    CursorPaginationParams,
    PageParams,
    PaginationError,
)
from tracecat.tables.common import ColumnHasDuplicateValuesError
from tracecat.tables.enums import SqlType
from tracecat.tables.exceptions import TableRowError
from tracecat.tables.folders.service import TableFolderService
from tracecat.tables.importer import CSVImporter, normalize_csv_header
from tracecat.tables.row_history import TableRowHistoryService
from tracecat.tables.schema_events import TableSchemaEventsService
from tracecat.tables.schemas import (
    InferredColumn,
    TableColumnCreate,
    TableColumnRead,
    TableColumnUpdate,
    TableCreate,
    TableImportResponse,
    TableMoveToFolder,
    TableRead,
    TableReadMinimal,
    TableRowBatchDelete,
    TableRowBatchDeleteResponse,
    TableRowBatchUpdate,
    TableRowBatchUpdateResponse,
    TableRowHistoryRead,
    TableRowInsert,
    TableRowInsertBatch,
    TableRowInsertBatchResponse,
    TableRowRead,
    TableRowUpdate,
    TableSchemaEventsRead,
    TableUpdate,
)
from tracecat.tables.search.router import router as search_router
from tracecat.tables.service import TablesService

router = APIRouter(prefix="/tables", tags=["tables"])


async def _read_csv_upload_with_limit(file: UploadFile, *, max_size: int) -> bytes:
    """Read an uploaded CSV file enforcing a maximum size limit."""
    chunk_size = 1024 * 1024  # 1MB chunks to balance throughput and memory
    total_read = 0
    buffer = bytearray()

    await file.seek(0)
    while True:
        chunk = await file.read(chunk_size)
        if not chunk:
            break
        total_read += len(chunk)
        if total_read > max_size:
            max_size_mb = max_size / (1024 * 1024)
            logger.warning(
                "CSV import exceeds size limit",
                filename=file.filename,
                declared_content_type=file.content_type,
                max_size_bytes=max_size,
            )
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail=(
                    f"CSV file exceeds maximum allowed size of {max_size_mb:.2f}MB"
                ),
            )
        buffer.extend(chunk)

    if total_read == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="CSV file appears to be empty",
        )

    return bytes(buffer)


async def _build_table_read(service: TablesService, table_id: TableID) -> TableRead:
    """Load a table with its columns and unique-index metadata."""
    table = await service.get_table(table_id, populate_existing=True)
    index_columns = await service.get_index(table)
    return TableRead(
        id=table.id,
        name=table.name,
        audit_enabled=table.audit_enabled,
        columns=[
            _build_column_read(column, index_columns=index_columns)
            for column in table.columns
        ],
    )


def _build_column_read(
    column: TableColumn, *, index_columns: list[str]
) -> TableColumnRead:
    return TableColumnRead(
        id=column.id,
        name=column.name,
        type=SqlType(column.type),
        nullable=column.nullable,
        default=column.default,
        is_index=column.name in index_columns,
        options=column.options,
    )


@router.get("")
@require_scope("table:read")
async def list_tables(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> list[TableReadMinimal]:
    """List all tables."""
    service = TablesService(session, role=role)
    tables = await service.list_tables()
    return [
        TableReadMinimal.model_validate(table, from_attributes=True) for table in tables
    ]


@router.post("", status_code=status.HTTP_201_CREATED)
@require_scope("table:create")
async def create_table(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    params: TableCreate,
) -> TableRead:
    """Create a new table."""
    service = TablesService(session, role=role)
    folder_service = TableFolderService(session, role=role)
    folder = None
    if params.folder_path and params.folder_path != "/":
        folder = await folder_service.get_folder_by_path(params.folder_path)
        if folder is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Folder with path '{params.folder_path}' not found",
            )
    try:
        table = await service.create_table(
            params, folder_id=folder.id if folder is not None else None
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    except ProgrammingError as e:
        # Drill down to the root cause
        while (cause := e.__cause__) is not None:
            e = cause
        if isinstance(e, DuplicateTableError):
            logger.warning(f"Duplicate table error: {e}")
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Table already exists",
            ) from e
        if isinstance(e, DuplicateColumnError):
            logger.warning(f"Duplicate column error: {e}")
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Column already exists",
            ) from e
        logger.error(f"Unexpected error creating table: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An error occurred while creating the table",
        ) from e
    return await _build_table_read(service, table.id)


@router.get("/{table_id}", response_model=TableRead)
@require_scope("table:read")
async def get_table(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    table_id: TableID,
) -> TableRead:
    """Get a table by ID."""
    service = TablesService(session, role=role)
    try:
        table = await service.get_table(table_id)
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e

    index_columns = await service.get_index(table)
    return TableRead(
        id=table.id,
        name=table.name,
        audit_enabled=table.audit_enabled,
        columns=[
            _build_column_read(column, index_columns=index_columns)
            for column in table.columns
        ],
    )


@router.get(
    "/{table_id}/csv",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/csv": {}}, "description": "Table rows as CSV"}},
)
@require_scope("table:read")
async def get_table_csv(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    table_id: TableID,
) -> StreamingResponse:
    """Download all rows of a table as a CSV file.

    Rows are ordered oldest first. System columns (`id`, `created_at`,
    `updated_at`) are omitted so the file can be imported back with
    `POST /tables/import` or `POST /tables/{table_id}/import`.
    """
    service = TablesService(session, role=role)
    try:
        table = await service.get_table(table_id)
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e

    return StreamingResponse(
        service.iter_rows_csv(table),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{table.name}.csv"'},
    )


@router.get("/{table_id}/schema-events")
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


@router.patch("/{table_id}", status_code=status.HTTP_200_OK)
@require_scope("table:update")
async def update_table(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    table_id: TableID,
    params: TableUpdate,
) -> TableRead:
    """Update table metadata."""
    service = TablesService(session, role=role)
    try:
        table = await service.get_table(table_id)
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    try:
        await service.update_table(table, params)
    except TracecatConflictError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"message": str(e), **(e.detail or {})},
        ) from e
    except ProgrammingError as e:
        # Drill down to the root cause
        while (cause := e.__cause__) is not None:
            e = cause
        if isinstance(e, DuplicateTableError):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(e).replace("relation", "table").capitalize(),
            ) from e
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An error occurred while updating the table",
        ) from e
    return await _build_table_read(service, table.id)


@router.delete("/{table_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_scope("table:delete")
async def delete_table(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    table_id: TableID,
) -> None:
    """Delete a table."""
    service = TablesService(session, role=role)
    try:
        table = await service.get_table(table_id)
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    try:
        await service.delete_table(table)
    except TracecatConflictError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"message": str(e), **(e.detail or {})},
        ) from e


@router.post("/{table_id}/move", status_code=status.HTTP_204_NO_CONTENT)
@require_scope("table:update")
async def move_table(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    table_id: TableID,
    params: TableMoveToFolder,
) -> None:
    """Move a table to a folder or the workspace root."""
    folder_service = TableFolderService(session, role=role)
    folder = None
    if params.folder_path is not None and params.folder_path != "/":
        folder = await folder_service.get_folder_by_path(params.folder_path)
        if folder is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Folder with path {params.folder_path} not found",
            )
    try:
        await folder_service.move_table(table_id, folder)
    except TracecatNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc


@router.post("/{table_id}/columns", status_code=status.HTTP_201_CREATED)
@require_scope("table:create")
async def create_column(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    table_id: TableID,
    params: TableColumnCreate,
) -> TableColumnRead:
    """Add a column to a table."""
    service = TablesService(session, role=role)
    try:
        table = await service.get_table(table_id)
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    try:
        column = await service.create_column(table, params)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    except ProgrammingError as e:
        # Drill down to the root cause
        while (cause := e.__cause__) is not None:
            e = cause
        if isinstance(e, DuplicateColumnError):
            # Format: 'column "field>" of relation "<table>" already exists'
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(e).replace("relation", "table").capitalize(),
            ) from e
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred",
        ) from e
    index_columns = await service.get_index(table)
    return _build_column_read(column, index_columns=index_columns)


@router.patch(
    "/{table_id}/columns/{column_id}",
    status_code=status.HTTP_200_OK,
)
@require_scope("table:update")
async def update_column(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    table_id: TableID,
    column_id: TableColumnID,
    params: TableColumnUpdate,
) -> TableColumnRead:
    """Update a column."""
    service = TablesService(session, role=role)
    try:
        column = await service.get_column(table_id, column_id)
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    try:
        updated_column = await service.update_column(column, params)
    except ColumnHasDuplicateValuesError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e),
        ) from e
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    except ProgrammingError as e:
        # Drill down to the root cause
        while (cause := e.__cause__) is not None:
            e = cause
        if isinstance(e, DuplicateColumnError):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(e).replace("relation", "table").capitalize(),
            ) from e
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred",
        ) from e
    table = await service.get_table(table_id)
    index_columns = await service.get_index(table)
    return _build_column_read(updated_column, index_columns=index_columns)


@router.delete(
    "/{table_id}/columns/{column_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
@require_scope("table:delete")
async def delete_column(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    table_id: TableID,
    column_id: TableColumnID,
) -> None:
    """Delete a column from a table."""
    service = TablesService(session, role=role)
    try:
        column = await service.get_column(table_id, column_id)
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    await service.delete_column(column)


@router.get("/{table_id}/rows")
@require_scope("table:read")
async def list_rows(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    table_id: TableID,
    limit: int = Query(
        default=config.TRACECAT__LIMIT_DEFAULT,
        ge=config.TRACECAT__LIMIT_MIN,
        le=config.TRACECAT__LIMIT_CURSOR_MAX,
    ),
    cursor: str | None = Query(default=None),
    reverse: bool = Query(default=False),
    order_by: str | None = Query(default=None, description="Column name to order by"),
    sort: Literal["asc", "desc"] | None = Query(
        default=None, description="Sort direction (asc or desc)"
    ),
    search_term: str | None = Query(
        default=None,
        max_length=1000,
        description="Text to search for in text-searchable columns",
    ),
    search_column: str | None = Query(
        default=None, description="Restrict search_term to this column"
    ),
) -> CursorPaginatedResponse[TableRowRead]:
    """List table rows with cursor-based pagination, sorting and text search."""
    service = TablesService(session, role=role)
    try:
        table = await service.get_table(table_id)
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e

    params = CursorPaginationParams(
        limit=limit,
        cursor=cursor,
        reverse=reverse,
    )

    try:
        response = await service.list_rows(
            table,
            params,
            search_term=search_term,
            order_by=order_by,
            sort=sort,
            search_column=search_column,
        )
    except ValueError as e:
        logger.warning(f"Invalid request for list rows: {e}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to list rows: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve rows",
        ) from e

    # Convert the response items to TableRowRead format
    return CursorPaginatedResponse(
        items=[TableRowRead.model_validate(row) for row in response.items],
        next_cursor=response.next_cursor,
        prev_cursor=response.prev_cursor,
        has_more=response.has_more,
        has_previous=response.has_previous,
    )


@router.get("/{table_id}/rows/{row_id}")
@require_scope("table:read")
async def get_row(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    table_id: TableID,
    row_id: UUID,
) -> TableRowRead:
    """Get a row by ID."""
    service = TablesService(session, role=role)
    try:
        table = await service.get_table(table_id)
        row = await service.get_row(table, row_id)
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    return TableRowRead.model_validate(row)


@router.get("/{table_id}/rows/{row_id}/history")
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


@router.post("/{table_id}/rows", status_code=status.HTTP_201_CREATED)
@require_scope("table:create")
async def insert_row(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    table_id: TableID,
    params: TableRowInsert,
) -> TableRowRead:
    """Create a new row in a table."""
    service = TablesService(session, role=role)
    try:
        table = await service.get_table(table_id)
        row = await service.insert_row(table, params)
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    except ValueError as e:
        if "duplicate values" in str(e):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Duplicate value detected in a unique column. Please use a different value.",
            ) from e
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(e),
            ) from e
    return TableRowRead.model_validate(row)


@router.delete("/{table_id}/rows/{row_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_scope("table:delete")
async def delete_row(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    table_id: TableID,
    row_id: UUID,
) -> None:
    """Delete a row from a table."""
    service = TablesService(session, role=role)
    try:
        table = await service.get_table(table_id)
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    await service.delete_row(table, row_id)


@router.patch("/{table_id}/rows/{row_id}")
@require_scope("table:update")
async def update_row(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    table_id: TableID,
    row_id: UUID,
    params: TableRowUpdate,
) -> TableRowRead:
    """Update a row in a table."""
    service = TablesService(session, role=role)
    try:
        table = await service.get_table(table_id)
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    try:
        row = await service.update_row(table, row_id, params.data)
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    except DBAPIError as e:
        logger.exception("Database error occurred during row update")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A database error occurred. Please check your input and try again.",
        ) from e
    return TableRowRead.model_validate(row)


@router.post("/{table_id}/rows/batch", status_code=status.HTTP_201_CREATED)
@require_scope("table:create")
async def batch_insert_rows(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    table_id: TableID,
    params: TableRowInsertBatch,
) -> TableRowInsertBatchResponse:
    """Insert multiple rows into a table atomically.

    All rows will be inserted in a single transaction. If any row fails,
    the entire batch will be rolled back.
    """
    service = TablesService(session, role=role)
    try:
        table = await service.get_table(table_id)
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e

    try:
        count = await service.batch_insert_rows(table, params.rows)
        return TableRowInsertBatchResponse(rows_inserted=count)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e


@router.post("/{table_id}/rows/batch-delete")
async def batch_delete_rows(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    table_id: TableID,
    params: TableRowBatchDelete,
) -> TableRowBatchDeleteResponse:
    """Delete multiple rows from a table."""
    service = TablesService(session, role=role)
    try:
        table = await service.get_table(table_id)
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e

    try:
        count = await service.batch_delete_rows(table, params.row_ids)
        return TableRowBatchDeleteResponse(rows_deleted=count)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    except DBAPIError as e:
        logger.error("Database error occurred during batch row delete")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A database error occurred. Please check your input and try again.",
        ) from e


@router.post("/{table_id}/rows/batch-update")
async def batch_update_rows(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    table_id: TableID,
    params: TableRowBatchUpdate,
) -> TableRowBatchUpdateResponse:
    """Update multiple rows in a table with the same data."""
    service = TablesService(session, role=role)
    try:
        table = await service.get_table(table_id)
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e

    try:
        count = await service.batch_update_rows(table, params.row_ids, params.data)
        return TableRowBatchUpdateResponse(rows_updated=count)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    except DBAPIError as e:
        logger.error("Database error occurred during batch row update")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A database error occurred. Please check your input and try again.",
        ) from e


async def get_column_mapping(column_mapping: str = Form(...)) -> dict[str, str]:
    try:
        return orjson.loads(column_mapping)
    except orjson.JSONDecodeError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid JSON format for column_mapping",
        ) from e


@router.post("/import", status_code=status.HTTP_201_CREATED)
@require_scope("table:create")
async def import_table_from_csv(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    file: UploadFile = File(...),
    table_name: str | None = Form(default=None),
    folder_path: str | None = Form(default=None),
) -> TableImportResponse:
    """Create a new table by importing a CSV file."""
    service = TablesService(session, role=role)
    folder_service = TableFolderService(session, role=role)
    folder = None
    if folder_path and folder_path != "/":
        folder = await folder_service.get_folder_by_path(folder_path)
        if folder is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Folder with path '{folder_path}' not found",
            )

    try:
        contents = await _read_csv_upload_with_limit(
            file, max_size=config.TRACECAT__MAX_TABLE_IMPORT_SIZE_BYTES
        )
        table, rows_inserted, inferred_columns = await service.import_table_from_csv(
            contents=contents,
            filename=file.filename,
            table_name=table_name,
            folder_id=folder.id if folder is not None else None,
        )
        table_with_columns = await service.get_table(table.id)
        index_columns = await service.get_index(table_with_columns)
        table_read = TableRead(
            id=table_with_columns.id,
            name=table_with_columns.name,
            audit_enabled=table_with_columns.audit_enabled,
            columns=[
                TableColumnRead(
                    id=column.id,
                    name=column.name,
                    type=SqlType(column.type),
                    nullable=column.nullable,
                    default=column.default,
                    is_index=column.name in index_columns,
                    options=column.options,
                )
                for column in table_with_columns.columns
            ],
        )
        return TableImportResponse(
            table=table_read,
            rows_inserted=rows_inserted,
            column_mapping=[
                InferredColumn(
                    csv_header=column.original_name,
                    field_name=column.name,
                    field_type=column.type,
                )
                for column in inferred_columns
            ],
        )
    except (HTTPException, TableRowError):
        raise
    except TracecatImportError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e)
        ) from e
    except Exception as e:
        logger.warning(f"Unexpected error during table import: {e}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Error processing CSV",
        ) from e


@router.post("/{table_id}/import", status_code=status.HTTP_201_CREATED)
@require_scope("table:create")
async def import_csv(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    table_id: TableID,
    file: UploadFile = File(...),
    column_mapping: dict[str, str] = Depends(get_column_mapping),
) -> TableRowInsertBatchResponse:
    """Import data from a CSV file into a table."""
    service = TablesService(session, role=role)

    # Get table info
    try:
        table = await service.get_table(table_id)
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e

    # Initialize import service
    importer = CSVImporter(table.columns)

    # Process CSV file
    csv_file: StringIO | None = None
    try:
        contents = await _read_csv_upload_with_limit(
            file, max_size=config.TRACECAT__MAX_TABLE_IMPORT_SIZE_BYTES
        )
        csv_file = StringIO(contents.decode("utf-8-sig"))
        csv_reader = csv.DictReader(csv_file)
        csv_headers = csv_reader.fieldnames or []
        if not csv_headers:
            raise TracecatImportError("CSV file must include a header row")

        normalized_headers = [
            normalize_csv_header(header or "") for header in csv_headers
        ]
        seen_normalized_headers: set[str] = set()
        canonical_headers: list[str] = []
        reader_fieldnames: list[str | None] = []
        duplicate_header_count = 0

        for header, normalized in zip(csv_headers, normalized_headers, strict=False):
            header_value = header or ""
            if normalized in seen_normalized_headers:
                duplicate_header_count += 1
                # Preserve column positions while dropping duplicate headers:
                # DictReader will map these duplicate cells under key None.
                reader_fieldnames.append(None)
                continue
            seen_normalized_headers.add(normalized)
            canonical_headers.append(header_value)
            reader_fieldnames.append(header_value)

        if duplicate_header_count:
            logger.info(
                "CSV contains duplicate headers; keeping first occurrence",
                duplicate_header_count=duplicate_header_count,
            )

        csv_reader.fieldnames = cast(list[str], reader_fieldnames)

        header_set = set(canonical_headers)
        normalized_header_set = seen_normalized_headers
        missing_mapped_headers = [
            csv_col
            for csv_col, table_col in column_mapping.items()
            if table_col
            and table_col != "skip"
            and csv_col not in header_set
            and normalize_csv_header(csv_col) not in normalized_header_set
        ]
        if missing_mapped_headers:
            missing_headers_display = ", ".join(sorted(set(missing_mapped_headers)))
            raise TracecatImportError(
                "Mapped CSV columns not found in file headers: "
                f"{missing_headers_display}"
            )

        current_chunk: list[dict[str, Any]] = []

        # Process rows in chunks
        for row_number, row in enumerate(csv_reader, start=2):
            mapped_row = importer.map_row(row, column_mapping, row_number=row_number)
            current_chunk.append(mapped_row)

            if len(current_chunk) >= importer.chunk_size:
                await importer.process_chunk(current_chunk, service, table)
                current_chunk = []

        # Process remaining rows
        await importer.process_chunk(current_chunk, service, table)
    except (HTTPException, TableRowError):
        raise
    except TracecatImportError as e:
        logger.warning(f"Error during import: {e}")
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(e),
        ) from e
    except Exception as e:
        logger.warning(f"Unexpected error during import: {e}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Error processing CSV",
        ) from e
    finally:
        if csv_file is not None:
            csv_file.close()

    return TableRowInsertBatchResponse(rows_inserted=importer.total_rows_inserted)


# Table lifecycle routes share the public table prefix, not internal query routes.
router.include_router(search_router)
