import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Self, TypedDict
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from tracecat import config
from tracecat.auth.schemas import UserRead
from tracecat.change_sets.schemas import ChangeSetRead
from tracecat.core.schemas import Schema
from tracecat.identifiers import TableColumnID, TableID, TableRowID
from tracecat.pagination import CursorPaginatedResponse
from tracecat.query.aggregations import AggregationSpec
from tracecat.query.filters import Filter
from tracecat.tables.common import (
    coerce_multi_select_value,
    coerce_select_value,
    normalize_column_options,
)
from tracecat.tables.enums import RowChangeOperation, SqlType, TableSchemaEventType

IDENTIFIER_PATTERN = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")


def _validate_identifier_name(value: str, *, kind: str) -> str:
    if not IDENTIFIER_PATTERN.match(value):
        raise ValueError(
            f"{kind} name must contain only letters, numbers, and underscores, and start with a letter or underscore"
        )
    return value


class TableColumnRead(BaseModel):
    """Definition for a table column."""

    id: TableColumnID
    name: str
    type: SqlType
    nullable: bool = True
    default: Any | None = None
    is_index: bool = False
    options: list[str] | None = None


class TableColumnCreate(BaseModel):
    """Create model for a table column."""

    name: str = Field(
        ...,
        description="The name of the column",
        min_length=1,
        max_length=100,
    )
    type: SqlType = Field(
        ...,
        description="The SQL type of the column",
        min_length=1,
        max_length=100,
    )
    nullable: bool = True
    default: Any | None = None
    is_index: bool = Field(
        default=False,
        description="Whether to create a unique index on the column",
    )
    options: list[str] | None = None

    @field_validator("name")
    @classmethod
    def validate_column_name(cls, value: str) -> str:
        """Validate column name to prevent SQL injection."""
        return _validate_identifier_name(value, kind="Column")

    @model_validator(mode="after")
    def validate_enum_options(self) -> "TableColumnCreate":
        normalized = normalize_column_options(self.options)
        self.options = normalized

        if self.type in (SqlType.SELECT, SqlType.MULTI_SELECT):
            if not self.options:
                raise ValueError(
                    "SELECT and MULTI_SELECT columns must define at least one option"
                )
            if self.default is not None:
                if self.type is SqlType.SELECT:
                    self.default = coerce_select_value(
                        self.default, options=self.options
                    )
                elif self.type is SqlType.MULTI_SELECT:
                    self.default = coerce_multi_select_value(
                        self.default, options=self.options
                    )
        elif self.options:
            raise ValueError("Options are only supported for SELECT or MULTI_SELECT")

        return self


class TableColumnUpdate(BaseModel):
    """Update model for a table column."""

    name: str | None = Field(
        default=None,
        description="The name of the column",
        min_length=1,
        max_length=100,
    )
    type: SqlType | None = Field(
        default=None,
        description="The SQL type of the column",
        min_length=1,
        max_length=100,
    )
    nullable: bool | None = Field(
        default=None,
        description="Whether the column can be null",
    )
    default: Any | None = Field(
        default=None,
        description="The default value of the column",
    )
    is_index: bool | None = Field(
        default=None,
        description="True creates a unique index, False drops it, None leaves unchanged.",
    )
    options: list[str] | None = Field(default=None)

    @field_validator("name")
    @classmethod
    def validate_column_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_identifier_name(value, kind="Column")

    @model_validator(mode="after")
    def normalise_options(self) -> "TableColumnUpdate":
        if self.options is not None:
            self.options = normalize_column_options(self.options) or []
        return self


class TableRowRead(BaseModel):
    """Read model for a table row."""

    model_config = ConfigDict(extra="allow")
    id: TableRowID
    created_at: datetime
    updated_at: datetime


class TableRowUpdate(BaseModel):
    """Update model for a table row."""

    data: dict[str, Any]


class TableRowInsert(BaseModel):
    """Insert model for a table row."""

    data: dict[str, Any]
    upsert: bool = False


class TableRowInsertBatch(BaseModel):
    """Request body for batch inserting rows."""

    rows: list[dict[str, Any]]
    upsert: bool = False


class TableRowInsertBatchResponse(BaseModel):
    """Response for batch insert operation."""

    rows_inserted: int


class TableRowBatchDelete(BaseModel):
    """Request body for batch deleting rows."""

    row_ids: list[UUID] = Field(..., min_length=1, max_length=1000)


class TableRowBatchDeleteResponse(BaseModel):
    """Response for batch delete operation."""

    rows_deleted: int


class TableRowBatchUpdate(BaseModel):
    """Request body for batch updating rows."""

    row_ids: list[UUID] = Field(..., min_length=1, max_length=1000)
    data: dict[str, Any] = Field(..., min_length=1)


class TableRowBatchUpdateResponse(BaseModel):
    """Response for batch update operation."""

    rows_updated: int


type TableAggregateValue = str | bool | int | float | Decimal | datetime | date | None


class TableAggregateRequest(AggregationSpec):
    """Filter and aggregate rows in one workspace table.

    ``sum`` over INTEGER or NUMERIC, every ``mean`` and ``median``, and
    ``min``/``max`` over NUMERIC are widened to float8 JSON numbers. TEXT and
    SELECT group keys use their first 256 characters, so longer values with the
    same prefix collapse into one group. NUMERIC group keys serialize as decimal
    strings so distinct values retain their exact identities.
    """

    filters: Filter | None = Field(default=None)
    limit: int = Field(
        default=config.TRACECAT__LIMIT_AGG_GROUPS_DEFAULT,
        ge=1,
        le=config.TRACECAT__LIMIT_AGG_GROUPS_MAX,
    )


class AggregateResponse(BaseModel):
    """Flat aggregation groups and whether the configured limit was exceeded."""

    # Output keys are caller-defined aliases, so a fixed object model cannot
    # describe each group. Values remain a closed union of supported SQL types.
    groups: list[dict[str, TableAggregateValue]]
    truncated: bool


class TableReadMinimal(Schema):
    """Read model for a table."""

    id: TableID
    name: str
    folder_id: UUID | None = None
    created_at: datetime
    updated_at: datetime


class TableMoveToFolder(Schema):
    """Payload for moving a table into a folder or the workspace root."""

    folder_path: str | None = Field(default=None)


class TableRead(Schema):
    """Read model for a table."""

    id: TableID
    name: str
    columns: list[TableColumnRead]
    audit_enabled: bool = Field(
        default=True,
        description=(
            "The table's row history setting: whether its row writes are "
            "recorded. History is also off for every table while the "
            "operator's TRACECAT__TABLE_ROW_AUDIT_ENABLED switch is off."
        ),
    )


class InferredColumn(BaseModel):
    """Inferred column mapping between CSV headers and table columns."""

    csv_header: str = Field(
        ...,
        description="Original column header in the CSV file",
    )
    field_name: str = Field(
        ...,
        description="Column name created in Tracecat",
    )
    field_type: SqlType = Field(
        ...,
        description="Inferred SQL type for the column",
    )


class TableCreate(BaseModel):
    """Create model for a table."""

    name: str = Field(
        ...,
        description="The name of the table",
        min_length=1,
        max_length=100,
    )
    columns: list[TableColumnCreate] = Field(
        default_factory=list,
        description="The columns of the table",
    )
    folder_path: str | None = Field(
        default=None,
        description="Folder to create the table in. Defaults to the workspace root.",
    )

    @field_validator("name")
    @classmethod
    def validate_table_name(cls, value: str) -> str:
        """Validate table name to prevent SQL injection."""
        return _validate_identifier_name(value, kind="Table")


class TableUpdate(BaseModel):
    """Update model for a table."""

    name: str | None = Field(
        default=None,
        description="The name of the table",
        min_length=1,
        max_length=100,
    )
    audit_enabled: bool | None = Field(
        default=None,
        description=(
            "The table's row history setting: record every row insert, update "
            "and delete. Turning it off stops new history lines; existing ones "
            "are kept. History is also off for every table while the "
            "operator's TRACECAT__TABLE_ROW_AUDIT_ENABLED switch is off."
        ),
    )

    @field_validator("name")
    @classmethod
    def validate_table_name(cls, value: str | None) -> str | None:
        """Validate table name to prevent SQL injection."""
        if value is None:
            return None
        return _validate_identifier_name(value, kind="Table")


class TableSnapshot(Schema):
    """A table's definition, as table created and deleted events record it."""

    name: str
    columns: list[TableColumnRead]


class ColumnSnapshot(Schema):
    """A column's definition, as column created and deleted events record it."""

    column: TableColumnRead


class TableSettings(TypedDict, total=False):
    """Mutable settings recorded in table update schema events."""

    name: str
    audit_enabled: bool


class ColumnSettings(TypedDict):
    """A column's settings by name, for diffing an update into schema events."""

    name: str
    type: str
    nullable: bool
    default: Any
    options: list[str] | None


class TableSchemaChange(Schema):
    """The settings a table or column update changed, before and after.

    Only settings whose value changed are kept. A rename is a ``name``
    change, a retype a ``type`` change, and a unique index change an
    ``is_index`` change.
    """

    column_id: TableColumnID | None = Field(
        default=None,
        description="The column changed; absent for a table update.",
        exclude_if=lambda value: value is None,
    )
    column_name: str | None = Field(
        default=None,
        description="The column's name after the change; absent for a table update.",
        exclude_if=lambda value: value is None,
    )
    old: dict[str, Any]
    new: dict[str, Any]


type TableSchemaEventData = TableSnapshot | ColumnSnapshot | TableSchemaChange

_SCHEMA_EVENT_DATA: dict[TableSchemaEventType, type[Schema]] = {
    TableSchemaEventType.TABLE_CREATED: TableSnapshot,
    TableSchemaEventType.TABLE_DELETED: TableSnapshot,
    TableSchemaEventType.TABLE_UPDATED: TableSchemaChange,
    TableSchemaEventType.COLUMN_CREATED: ColumnSnapshot,
    TableSchemaEventType.COLUMN_DELETED: ColumnSnapshot,
    TableSchemaEventType.COLUMN_UPDATED: TableSchemaChange,
}


class TableSchemaEventRead(Schema):
    """One change to a table's schema, with who made it."""

    id: UUID
    type: TableSchemaEventType
    data: TableSchemaEventData = Field(
        ...,
        description=(
            "What changed; the shape depends on `type`: a `TableSnapshot` for "
            "`table_created` and `table_deleted`, a `ColumnSnapshot` for "
            "`column_created` and `column_deleted`, and a `TableSchemaChange` "
            "for `table_updated` and `column_updated`. Row values are never "
            "recorded."
        ),
    )
    created_at: datetime
    actor: ChangeSetRead | None = Field(
        default=None,
        description="Who made the change and how. Null if it was not recorded.",
    )

    @model_validator(mode="after")
    def _data_matches_type(self) -> Self:
        expected = _SCHEMA_EVENT_DATA[self.type]
        if not isinstance(self.data, expected):
            raise ValueError(f"{self.type} events carry {expected.__name__} data")
        if (
            self.type is TableSchemaEventType.COLUMN_UPDATED
            and isinstance(self.data, TableSchemaChange)
            and self.data.column_id is None
        ):
            raise ValueError("column_updated events name their column")
        return self


class TableSchemaEventsRead(CursorPaginatedResponse[TableSchemaEventRead]):
    """A page of a table's schema history, newest first, with the people it names."""

    users: list[UserRead] = Field(
        default_factory=list,
        description="The people the page's actors name, by user ID.",
    )


class TableImportResponse(BaseModel):
    """Response model for importing a table from CSV."""

    table: TableRead
    rows_inserted: int
    column_mapping: list[InferredColumn]


class TableRowChangeRead(Schema):
    """One change to a table row: an insert, an update or a delete."""

    id: UUID
    operation: RowChangeOperation
    old: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Values before the change: the whole row for a delete, the "
            "changed columns for an update, null for an insert. A value over "
            '64 KB reads as {"truncated": true, "sha256": ..., "bytes": ...}.'
        ),
    )
    new: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Values after the change: the whole row for an insert, the "
            "changed columns for an update, null for a delete."
        ),
    )
    created_at: datetime
    actor: ChangeSetRead | None = Field(
        default=None,
        description="Who made the change, and how. Null if it was not recorded.",
    )
    overridden_by: ChangeSetRead | None = Field(
        default=None,
        description=(
            "For a change an agent made, or one made via a workflow: the first "
            "person whose direct change replaced one of its values, meaning "
            "that change was the next one to that column (a delete replaces "
            "every column). Null if none."
        ),
    )
    is_override: bool = Field(
        default=False,
        description=(
            "A person's direct change that replaced a value an agent or a workflow set."
        ),
    )


class TableRowStateRead(Schema):
    """A table row as it was at a moment, rebuilt from its history."""

    table_id: UUID
    row_id: UUID
    as_of: datetime = Field(..., description="The moment the state is for.")
    deleted: bool = Field(
        ...,
        description="The row had been deleted by as_of; row is its last values.",
    )
    row: dict[str, Any] = Field(
        ...,
        description=(
            "The row's visible columns. updated_at is the time of the last "
            "history line applied (the insert, if no update followed). A value "
            'over 64 KB reads as {"truncated": true, "sha256": ..., "bytes": ...}.'
        ),
    )
    inserted_at: datetime = Field(..., description="When the row was inserted.")
    deleted_at: datetime | None = Field(
        default=None, description="When the row was deleted, if by as_of."
    )
    applied_change_ids: list[UUID] = Field(
        ...,
        description=(
            "The history lines the state was built from, oldest first: the "
            "insert, then each update and the delete up to as_of."
        ),
    )


class TableRowHistoryRead(CursorPaginatedResponse[TableRowChangeRead]):
    """A page of a row's history, newest first, with the people it names."""

    users: list[UserRead] = Field(
        default_factory=list,
        description="The people the page's actors name, by user ID.",
    )
