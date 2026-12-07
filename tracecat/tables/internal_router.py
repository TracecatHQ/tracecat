"""Internal router for table operations (SDK/UDF use)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, NoReturn
from uuid import UUID

import orjson
from asyncpg import DuplicateColumnError, DuplicateTableError
from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, Field
from pydantic_core import to_jsonable_python
from sqlalchemy.exc import ProgrammingError

from tracecat import config
from tracecat.auth.dependencies import ExecutorWorkspaceRole
from tracecat.authz.controls import require_scope
from tracecat.db.dependencies import AsyncDBSession
from tracecat.db.models import Table, TableColumn
from tracecat.exceptions import (
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.expressions.functions import tabulate
from tracecat.logger import logger
from tracecat.pagination import CursorPaginatedResponse, CursorPaginationParams
from tracecat.query.errors import TracecatQueryOverflowError
from tracecat.search.router import router as semantic_search_router
from tracecat.tables.common import coerce_optional_to_utc_datetime
from tracecat.tables.enums import SqlType
from tracecat.tables.schemas import (
    AggregateResponse,
    TableAggregateRequest,
    TableColumnCreate,
    TableColumnRead,
    TableColumnUpdate,
    TableCreate,
    TableRead,
    TableRowInsert,
    TableRowInsertBatch,
    TableUpdate,
)
from tracecat.tables.service import TablesService, validate_identifier

router = APIRouter(
    prefix="/internal/tables", tags=["internal-tables"], include_in_schema=False
)

router.include_router(semantic_search_router)


class TableCreateRequest(BaseModel):
    name: str
    columns: list[TableColumnCreate] = Field(default_factory=list)
    raise_on_duplicate: bool = True


class TableLookupRequest(BaseModel):
    columns: list[str]
    values: list[Any]
    limit: int | None = Field(
        default=None,
        ge=config.TRACECAT__LIMIT_MIN,
        le=config.TRACECAT__LIMIT_CURSOR_MAX,
    )
    cursor: str | None = None
    paginate: bool = False


class TableExistsRequest(BaseModel):
    columns: list[str]
    values: list[Any]


class TableSearchRequest(BaseModel):
    search_term: str | None = None
    start_time: datetime | None = None
    end_time: datetime | None = None
    updated_before: datetime | None = None
    updated_after: datetime | None = None
    cursor: str | None = None
    reverse: bool = False
    limit: int = Field(
        default=config.TRACECAT__LIMIT_TABLE_SEARCH_DEFAULT,
        ge=config.TRACECAT__LIMIT_MIN,
        le=config.TRACECAT__LIMIT_CURSOR_MAX,
    )


class TableRowUpdate(BaseModel):
    data: dict[str, Any]


TableDownloadFormat = Literal["json", "ndjson", "csv", "markdown"]


def _programming_error_root(exc: ProgrammingError) -> BaseException:
    root: BaseException = exc
    while root.__cause__ is not None:
        root = root.__cause__
    return root


def _raise_table_programming_error(
    exc: ProgrammingError,
    *,
    action: str,
) -> NoReturn:
    root = _programming_error_root(exc)
    if isinstance(root, DuplicateTableError):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Table already exists",
        ) from exc
    if isinstance(root, DuplicateColumnError):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Column already exists",
        ) from exc
    logger.error("Unexpected table DDL error", action=action, error=str(root))
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail=f"An error occurred while {action}",
    ) from exc


async def _build_table_read(service: TablesService, table: Table) -> TableRead:
    """Build table metadata with index flags for internal callers."""
    index_columns = await service.get_index(table)
    return TableRead(
        id=table.id,
        name=table.name,
        audit_enabled=table.audit_enabled,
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
            for column in table.columns
        ],
    )


def _find_column_by_name(table: Table, column_name: str) -> TableColumn:
    column = next(
        (column for column in table.columns if column.name == column_name),
        None,
    )
    if column is not None:
        return column
    normalized_name = validate_identifier(column_name)
    column = next(
        (column for column in table.columns if column.name == normalized_name),
        None,
    )
    if column is None:
        raise TracecatNotFoundError(
            f"Column '{column_name}' not found in table '{table.name}'"
        )
    return column


@router.get("")
@require_scope("table:read")
async def list_tables(
    *,
    role: ExecutorWorkspaceRole,
    session: AsyncDBSession,
) -> list[dict[str, Any]]:
    """List all tables for the workspace."""
    service = TablesService(session, role=role)
    tables = await service.list_tables()
    return [table.to_dict() for table in tables]


@router.post("", status_code=status.HTTP_201_CREATED)
@require_scope("table:create")
async def create_table(
    *,
    role: ExecutorWorkspaceRole,
    session: AsyncDBSession,
    params: TableCreateRequest,
) -> dict[str, Any]:
    """Create a new table."""
    service = TablesService(session, role=role)
    try:
        table = await service.create_table(
            TableCreate(name=params.name, columns=params.columns)
        )
    except ProgrammingError as exc:
        root = _programming_error_root(exc)
        if isinstance(root, DuplicateTableError):
            if params.raise_on_duplicate:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Table already exists",
                ) from exc
            await session.rollback()
            table = await service.get_table_by_name(params.name)
        else:
            _raise_table_programming_error(exc, action="creating the table")
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    return table.to_dict()


@router.patch("/{table_name}", response_model=TableRead)
@require_scope("table:update")
async def update_table(
    *,
    role: ExecutorWorkspaceRole,
    session: AsyncDBSession,
    table_name: str,
    params: TableUpdate,
) -> TableRead:
    """Update table metadata by name."""
    service = TablesService(session, role=role)
    try:
        table = await service.get_table_by_name(table_name)
        updated = await service.update_table(table, params)
    except TracecatConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"message": str(exc), **(exc.detail or {})},
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except TracecatNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except ProgrammingError as exc:
        _raise_table_programming_error(exc, action="updating the table")
    return await _build_table_read(service, updated)


@router.get("/{table_name}/metadata", response_model=TableRead)
@require_scope("table:read")
async def get_table_metadata(
    *,
    role: ExecutorWorkspaceRole,
    session: AsyncDBSession,
    table_name: str,
) -> TableRead:
    """Get table metadata by name."""
    service = TablesService(session, role=role)
    try:
        table = await service.get_table_by_name(table_name)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except TracecatNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc

    return await _build_table_read(service, table)


@router.post("/{table_name}/columns", response_model=TableRead)
@require_scope("table:create")
async def create_column(
    *,
    role: ExecutorWorkspaceRole,
    session: AsyncDBSession,
    table_name: str,
    params: TableColumnCreate,
) -> TableRead:
    """Add a column to a table by name."""
    service = TablesService(session, role=role)
    try:
        table = await service.get_table_by_name(table_name)
        await service.create_column(table, params)
        refreshed = await service.get_table(table.id, populate_existing=True)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except TracecatNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except ProgrammingError as exc:
        _raise_table_programming_error(exc, action="creating the column")
    return await _build_table_read(service, refreshed)


@router.patch("/{table_name}/columns/{column_name}", response_model=TableRead)
@require_scope("table:update")
async def update_column(
    *,
    role: ExecutorWorkspaceRole,
    session: AsyncDBSession,
    table_name: str,
    column_name: str,
    params: TableColumnUpdate,
) -> TableRead:
    """Update a column on a table by table and column name."""
    service = TablesService(session, role=role)
    try:
        table = await service.get_table_by_name(table_name)
        column = _find_column_by_name(table, column_name)
        await service.update_column(column, params)
        refreshed = await service.get_table(table.id, populate_existing=True)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except TracecatNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except ProgrammingError as exc:
        _raise_table_programming_error(exc, action="updating the column")
    return await _build_table_read(service, refreshed)


@router.delete("/{table_name}/columns/{column_name}", response_model=TableRead)
@require_scope("table:delete")
async def delete_column(
    *,
    role: ExecutorWorkspaceRole,
    session: AsyncDBSession,
    table_name: str,
    column_name: str,
) -> TableRead:
    """Delete a column from a table by table and column name."""
    service = TablesService(session, role=role)
    try:
        table = await service.get_table_by_name(table_name)
        column = _find_column_by_name(table, column_name)
        await service.delete_column(column)
        refreshed = await service.get_table(table.id, populate_existing=True)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except TracecatNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except ProgrammingError as exc:
        _raise_table_programming_error(exc, action="deleting the column")
    return await _build_table_read(service, refreshed)


@router.post("/{table_name}/lookup")
@require_scope("table:read")
async def lookup_rows(
    *,
    role: ExecutorWorkspaceRole,
    session: AsyncDBSession,
    table_name: str,
    params: TableLookupRequest,
) -> list[dict[str, Any]] | CursorPaginatedResponse[dict[str, Any]]:
    """Lookup rows matching column/value pairs."""
    service = TablesService(session, role=role)
    try:
        if params.paginate or params.cursor is not None:
            page = await service.lookup_rows_page(
                table_name,
                columns=params.columns,
                values=params.values,
                limit=params.limit,
                cursor=params.cursor,
            )
            return page if params.paginate else page.items
        return await service.lookup_rows(
            table_name,
            columns=params.columns,
            values=params.values,
            limit=params.limit,
        )
    except TracecatNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except Exception as exc:
        logger.error(
            "Unexpected table lookup error",
            table=table_name,
            error=str(exc),
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Table lookup failed",
        ) from exc


@router.post(
    "/{table_name}/aggregate",
    response_model=AggregateResponse,
    description=(
        "Filter and aggregate rows in one PostgreSQL query. sum over INTEGER or "
        "NUMERIC, every mean and median, and min/max over NUMERIC are widened to "
        "float8 JSON numbers. TEXT and SELECT group keys use their first 256 "
        "characters, so longer values with the same prefix collapse into one group. "
        "NUMERIC group keys are returned as lossless decimal strings."
    ),
)
@require_scope("table:read")
async def aggregate_rows(
    *,
    role: ExecutorWorkspaceRole,
    session: AsyncDBSession,
    table_name: str,
    params: TableAggregateRequest,
) -> AggregateResponse:
    """Filter, group, and aggregate rows in a workspace table."""
    service = TablesService(session, role=role)
    try:
        return await service.aggregate_rows(table_name, params)
    except TracecatNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except TracecatQueryOverflowError:
        raise
    except (ValueError, TracecatValidationError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc


@router.post("/{table_name}/exists")
@require_scope("table:read")
async def exists_rows(
    *,
    role: ExecutorWorkspaceRole,
    session: AsyncDBSession,
    table_name: str,
    params: TableExistsRequest,
) -> bool:
    """Check if any rows match column/value pairs."""
    service = TablesService(session, role=role)
    try:
        return await service.exists_rows(
            table_name,
            columns=params.columns,
            values=params.values,
        )
    except TracecatNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc


@router.post("/{table_name}/search")
@require_scope("table:read")
async def search_rows(
    *,
    role: ExecutorWorkspaceRole,
    session: AsyncDBSession,
    table_name: str,
    params: TableSearchRequest,
) -> CursorPaginatedResponse[dict[str, Any]]:
    """Search rows in a table with optional filters."""
    service = TablesService(session, role=role)
    try:
        table = await service.get_table_by_name(table_name)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except TracecatNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc

    try:
        return await service.list_rows(
            table,
            params=CursorPaginationParams(
                limit=params.limit,
                cursor=params.cursor,
                reverse=params.reverse,
            ),
            search_term=params.search_term,
            start_time=coerce_optional_to_utc_datetime(params.start_time),
            end_time=coerce_optional_to_utc_datetime(params.end_time),
            updated_before=coerce_optional_to_utc_datetime(params.updated_before),
            updated_after=coerce_optional_to_utc_datetime(params.updated_after),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc


@router.post("/{table_name}/rows", status_code=status.HTTP_201_CREATED)
@require_scope("table:create")
async def insert_row(
    *,
    role: ExecutorWorkspaceRole,
    session: AsyncDBSession,
    table_name: str,
    params: TableRowInsert,
) -> dict[str, Any]:
    """Insert a row into a table."""
    service = TablesService(session, role=role)
    try:
        table = await service.get_table_by_name(table_name)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except TracecatNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc

    try:
        return await service.insert_row(table, params)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc


@router.post("/{table_name}/rows/batch", status_code=status.HTTP_201_CREATED)
@require_scope("table:create")
async def insert_rows_batch(
    *,
    role: ExecutorWorkspaceRole,
    session: AsyncDBSession,
    table_name: str,
    params: TableRowInsertBatch,
) -> int:
    """Insert multiple rows into a table atomically."""
    service = TablesService(session, role=role)
    try:
        table = await service.get_table_by_name(table_name)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except TracecatNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc

    try:
        return await service.batch_insert_rows(table, params.rows, upsert=params.upsert)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc


@router.patch("/{table_name}/rows/{row_id}")
@require_scope("table:update")
async def update_row(
    *,
    role: ExecutorWorkspaceRole,
    session: AsyncDBSession,
    table_name: str,
    row_id: UUID,
    params: TableRowUpdate,
) -> dict[str, Any]:
    """Update a row in a table."""
    service = TablesService(session, role=role)
    try:
        table = await service.get_table_by_name(table_name)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except TracecatNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc

    try:
        return await service.update_row(table, row_id=row_id, data=params.data)
    except TracecatNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc


@router.delete("/{table_name}/rows/{row_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_scope("table:delete")
async def delete_row(
    *,
    role: ExecutorWorkspaceRole,
    session: AsyncDBSession,
    table_name: str,
    row_id: UUID,
) -> None:
    """Delete a row from a table."""
    service = TablesService(session, role=role)
    try:
        table = await service.get_table_by_name(table_name)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except TracecatNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc

    try:
        await service.delete_row(table, row_id=row_id)
    except TracecatNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc


@router.get("/{table_name}/download")
@require_scope("table:read")
async def download_table(
    *,
    role: ExecutorWorkspaceRole,
    session: AsyncDBSession,
    table_name: str,
    format: TableDownloadFormat | None = Query(default=None),
    limit: int = Query(
        default=config.TRACECAT__LIMIT_TABLE_DOWNLOAD_DEFAULT,
        ge=config.TRACECAT__LIMIT_MIN,
        le=config.TRACECAT__LIMIT_TABLE_DOWNLOAD_MAX,
    ),
) -> list[dict[str, Any]] | str:
    """Download table data as JSON, NDJSON, CSV, or Markdown."""
    service = TablesService(session, role=role)
    try:
        table = await service.get_table_by_name(table_name)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except TracecatNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc

    # Download uses cursor pagination in chunks and is capped by download max.
    rows: list[dict[str, Any]] = []
    cursor: str | None = None
    while len(rows) < limit:
        page_size = min(limit - len(rows), config.TRACECAT__LIMIT_CURSOR_MAX)
        rows_page = await service.list_rows(
            table=table,
            params=CursorPaginationParams(
                limit=page_size, cursor=cursor, reverse=False
            ),
        )
        rows.extend(rows_page.items)
        if not rows_page.has_more or rows_page.next_cursor is None:
            break
        cursor = rows_page.next_cursor
    json_safe_rows = to_jsonable_python(rows, fallback=str)

    if format is None:
        return json_safe_rows
    if format == "json":
        return orjson.dumps(json_safe_rows).decode()
    if format == "ndjson":
        return "\n".join([orjson.dumps(row).decode() for row in json_safe_rows])
    if format in {"csv", "markdown"}:
        return tabulate(json_safe_rows, format)
    return tabulate(json_safe_rows, format)
