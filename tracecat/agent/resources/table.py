"""Workspace tables as agent resources."""

from __future__ import annotations

import datetime
import uuid
from collections.abc import Collection, Sequence
from typing import Any, Literal, TypedDict

from pydantic import BaseModel, ConfigDict, Field, with_config
from sqlalchemy import String, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.resources.spec import (
    ResourceKindSpec,
    ResourceOperation,
    ResourceToolError,
    ResourceToolErrorCode,
    SkillReference,
)
from tracecat.agent.resources.types import ResourceAccess, ResourceKind
from tracecat.agent.skill.types import SkillResources
from tracecat.db.models import AgentPresetVersionResource, Table, TableColumn
from tracecat.identifiers import WorkspaceID
from tracecat.tables.common import is_internal_column_name
from tracecat.tables.enums import SqlType


class _SearchRowsArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    search_term: str | None = Field(
        default=None, description="Text to search for across text and JSON columns."
    )
    limit: int = Field(default=50, ge=1, le=200, description="Maximum rows to return.")
    cursor: str | None = Field(default=None, description="Cursor for the next page.")


class _LookupRowsArguments[ColumnT](BaseModel):
    model_config = ConfigDict(extra="forbid")

    column: ColumnT = Field(description="Column to match.")
    value: Any = Field(description="Value the column must equal; null matches null.")
    limit: int = Field(default=50, ge=1, le=200, description="Maximum rows to return.")


class _InsertRowArguments[RowT](BaseModel):
    model_config = ConfigDict(extra="forbid")

    row_data: RowT = Field(description="Column values for the new row.")


class _UpdateRowArguments[RowT](BaseModel):
    model_config = ConfigDict(extra="forbid")

    row_id: uuid.UUID = Field(description="ID of the row to update.")
    row_data: RowT = Field(description="Column values to change.")


_COLUMN_TYPES: dict[SqlType, Any] = {
    SqlType.TEXT: str,
    SqlType.SELECT: str,
    SqlType.MULTI_SELECT: list[str],
    SqlType.INTEGER: int,
    SqlType.NUMERIC: float,
    SqlType.BOOLEAN: bool,
    SqlType.DATE: datetime.date,
    SqlType.TIMESTAMPTZ: datetime.datetime,
    SqlType.JSONB: Any,
}


def _user_columns(table: Table) -> list[TableColumn]:
    return [
        column for column in table.columns if not is_internal_column_name(column.name)
    ]


def _one_of(values: Sequence[str]) -> Any:
    return Literal.__getitem__(tuple(values))  # pyright: ignore[reportAttributeAccessIssue]


def _column_type(table: Table, column: TableColumn) -> Any:
    try:
        sql_type = SqlType(column.type)
        column_type = _COLUMN_TYPES[sql_type]
    except (ValueError, KeyError):
        raise ResourceToolError(
            f"Table '{table.name}' column '{column.name}' has unsupported type "
            f"'{column.type}'",
            code=ResourceToolErrorCode.UNSUPPORTED_COLUMN_TYPE,
        ) from None
    if column.options and sql_type == SqlType.SELECT:
        return _one_of(column.options)
    if column.options and sql_type == SqlType.MULTI_SELECT:
        return list[_one_of(column.options)]
    return column_type


def _row_type(table: Table) -> Any:
    columns = {
        column.name: _column_type(table, column) for column in _user_columns(table)
    }
    # total=False keeps omitted columns out of the call instead of nulling them.
    TableRow = TypedDict("TableRow", columns, total=False)  # pyright: ignore[reportArgumentType]
    return with_config(ConfigDict(extra="forbid"))(TableRow)


def _lookup_arguments(table: Table) -> type[BaseModel]:
    if names := [column.name for column in _user_columns(table)]:
        return _LookupRowsArguments[_one_of(names)]
    return _LookupRowsArguments[str]


def _insert_arguments(table: Table) -> type[BaseModel]:
    return _InsertRowArguments[_row_type(table)]


def _update_arguments(table: Table) -> type[BaseModel]:
    return _UpdateRowArguments[_row_type(table)]


class TableResourceKind(ResourceKindSpec[Table]):
    kind = ResourceKind.TABLE
    pinned_arg = "table"
    binding_column = AgentPresetVersionResource.__table__.c.table_id
    operations = (
        ResourceOperation(
            name="search_rows",
            access=ResourceAccess.READ,
            action="core.table.search_rows",
            summary="Search rows",
            arguments=_SearchRowsArguments,
            fixed_args={"paginate": True},
        ),
        ResourceOperation(
            name="lookup_rows",
            access=ResourceAccess.READ,
            action="core.table.lookup_many",
            summary="Get rows where a column equals a value",
            arguments=_lookup_arguments,
        ),
        ResourceOperation(
            name="insert_row",
            access=ResourceAccess.WRITE,
            action="core.table.insert_row",
            summary="Insert a row",
            arguments=_insert_arguments,
        ),
        ResourceOperation(
            name="update_row",
            access=ResourceAccess.WRITE,
            action="core.table.update_row",
            summary="Update a row by ID",
            arguments=_update_arguments,
        ),
    )

    async def load(
        self,
        session: AsyncSession,
        workspace_id: WorkspaceID,
        resource_ids: Collection[uuid.UUID],
    ) -> dict[uuid.UUID, Table]:
        stmt = select(Table).where(
            Table.workspace_id == workspace_id, Table.id.in_(resource_ids)
        )
        return {table.id: table for table in (await session.scalars(stmt)).all()}

    def skill_references(self, resources: SkillResources) -> list[SkillReference]:
        return [
            SkillReference(key=ref.name, access=ref.access) for ref in resources.tables
        ]

    async def resolve_skill_references(
        self,
        session: AsyncSession,
        workspace_id: WorkspaceID,
        keys: Collection[str],
    ) -> dict[str, uuid.UUID]:
        rows = await session.execute(
            select(Table.name, Table.id).where(
                Table.workspace_id == workspace_id, Table.name.in_(keys)
            )
        )
        return dict(rows.tuples().all())

    def name(self, resource: Table) -> str:
        return resource.name

    async def names_for_slugs(
        self,
        session: AsyncSession,
        workspace_id: WorkspaceID,
        slugs: Collection[str],
    ) -> dict[uuid.UUID, str]:
        if not slugs:
            return {}
        # Mirrors the slug before truncation, which leaves the slug a prefix.
        normalized = func.btrim(
            func.regexp_replace(func.lower(Table.name), "[^a-z0-9]+", "_", "g"),
            "_",
            type_=String,
        )
        stmt = select(Table.id, Table.name).where(
            Table.workspace_id == workspace_id,
            or_(*(normalized.startswith(slug, autoescape=True) for slug in slugs)),
        )
        return dict((await session.execute(stmt)).tuples().all())

    def describe(self, resource: Table) -> str:
        columns = ", ".join(
            f"{column.name} ({column.type})" for column in _user_columns(resource)
        )
        return f"Table {resource.name}. Columns: {columns or 'none'}."

    def pinned_value(self, resource_id: uuid.UUID, resource: Table) -> str:
        # core.table actions address tables by name; read it by ID per call.
        del resource_id
        return resource.name
