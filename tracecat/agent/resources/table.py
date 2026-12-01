"""Workspace tables as agent resources."""

from __future__ import annotations

import uuid
from collections.abc import Collection
from dataclasses import dataclass
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, WithJsonSchema, create_model
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.resources.enums import (
    ResourceAccess,
    ResourceKind,
    ResourceToolErrorCode,
)
from tracecat.agent.resources.exceptions import ResourceToolError
from tracecat.agent.resources.spec import ResourceKindSpec
from tracecat.agent.resources.types import (
    LoadedResource,
    ResourceOperation,
    SkillReference,
)
from tracecat.agent.skill.types import SkillResources
from tracecat.db.models import AgentPresetVersionResource, Table, TableColumn
from tracecat.identifiers import WorkspaceID
from tracecat.tables.common import column_json_schema, is_internal_column_name
from tracecat.tables.enums import SqlType


class _SearchRowsArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    search_term: str | None = Field(
        default=None, description="Text to search for across text and JSON columns."
    )
    limit: int = Field(default=50, ge=1, le=200, description="Maximum rows to return.")
    cursor: str | None = Field(default=None, description="Cursor for the next page.")


class _LookupRowsArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    column: str = Field(description="Column to match.")
    value: Any = Field(description="Value the column must equal; null matches null.")
    limit: int = Field(default=50, ge=1, le=200, description="Maximum rows to return.")


class _InsertRowArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    row_data: dict[str, Any] = Field(description="Column values for the new row.")


class _UpdateRowArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    row_id: uuid.UUID = Field(description="ID of the row to update.")
    row_data: dict[str, Any] = Field(description="Column values to change.")


def _user_columns(table: Table) -> list[TableColumn]:
    return [
        column for column in table.columns if not is_internal_column_name(column.name)
    ]


def _row_schema(table: Table, *, inserting: bool) -> dict[str, Any]:
    """JSON schema of ``row_data`` shown to the model.

    Rows are validated and coerced by the tables service, not here.
    """
    properties: dict[str, Any] = {}
    required: list[str] = []
    for column in _user_columns(table):
        try:
            sql_type = SqlType(column.type)
        except ValueError:
            raise ResourceToolError(
                f"Table '{table.name}' column '{column.name}' has unsupported type "
                f"'{column.type}'",
                code=ResourceToolErrorCode.UNSUPPORTED_COLUMN_TYPE,
            ) from None
        properties[column.name] = column_json_schema(
            sql_type, options=column.options, nullable=column.nullable
        )
        if inserting and not column.nullable and column.default is None:
            required.append(column.name)
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = required
    return schema


def _narrowed[M: BaseModel](
    base: type[M], field: str, schema: dict[str, Any], description: str
) -> type[M]:
    """``base`` with ``field`` described by ``schema`` but validated as before."""
    annotation = base.model_fields[field].annotation
    described = WithJsonSchema({**schema, "description": description})
    # Typed as Any: create_model takes field definitions as **kwargs.
    fields: dict[str, Any] = {field: (Annotated[annotation, described], ...)}
    return create_model(base.__name__.lstrip("_"), __base__=base, **fields)


@dataclass(frozen=True, slots=True, kw_only=True)
class LoadedTable(LoadedResource):
    table: Table

    def arguments(self, operation: ResourceOperation) -> type[BaseModel]:
        # An unsupported column fails only the tools that use it.
        match operation.name:
            case "lookup_rows":
                names = [column.name for column in _user_columns(self.table)]
                return _narrowed(
                    _LookupRowsArguments,
                    "column",
                    {"type": "string", "enum": names},
                    "Column to match.",
                )
            case "insert_row":
                return _narrowed(
                    _InsertRowArguments,
                    "row_data",
                    _row_schema(self.table, inserting=True),
                    "Column values for the new row.",
                )
            case "update_row":
                return _narrowed(
                    _UpdateRowArguments,
                    "row_data",
                    _row_schema(self.table, inserting=False),
                    "Column values to change.",
                )
        return operation.arguments


def _loaded_table(table: Table) -> LoadedTable:
    columns = ", ".join(
        f"{column.name} ({column.type})" for column in _user_columns(table)
    )
    return LoadedTable(
        name=table.name,
        description=f"Table {table.name}. Columns: {columns or 'none'}.",
        # core.table actions address tables by name; read it by ID per call.
        pinned_value=table.name,
        table=table,
    )


class TableResourceKind(ResourceKindSpec):
    kind = ResourceKind.TABLE
    pinned_arg = "table"
    binding_column = AgentPresetVersionResource.__table__.c.table_id
    read_scope = "table:read"
    update_scope = "table:update"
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
            arguments=_LookupRowsArguments,
        ),
        ResourceOperation(
            name="insert_row",
            access=ResourceAccess.WRITE,
            action="core.table.insert_row",
            summary="Insert a row",
            arguments=_InsertRowArguments,
        ),
        ResourceOperation(
            name="update_row",
            access=ResourceAccess.WRITE,
            action="core.table.update_row",
            summary="Update a row by ID",
            arguments=_UpdateRowArguments,
        ),
    )

    async def load(
        self,
        session: AsyncSession,
        workspace_id: WorkspaceID,
        resource_ids: Collection[uuid.UUID],
    ) -> dict[uuid.UUID, LoadedResource]:
        stmt = select(Table).where(
            Table.workspace_id == workspace_id, Table.id.in_(resource_ids)
        )
        return {
            table.id: _loaded_table(table)
            for table in (await session.scalars(stmt)).all()
        }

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
        # Tables store names lowercase; an exact match wins, as in get_table_by_name.
        lowered = {key: key.lower() for key in keys}
        rows = await session.execute(
            select(Table.name, Table.id).where(
                Table.workspace_id == workspace_id,
                Table.name.in_({*keys, *lowered.values()}),
            )
        )
        ids = dict(rows.tuples().all())
        return {
            key: table_id
            for key in keys
            if (table_id := ids.get(key) or ids.get(lowered[key])) is not None
        }
