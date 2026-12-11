import csv
import functools
import itertools
import json
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Sequence
from datetime import datetime
from io import StringIO
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

import sqlalchemy as sa
from asyncpg.exceptions import (
    CardinalityViolationError,
    DataError,
    DatatypeMismatchError,
    InFailedSQLTransactionError,
    InvalidCachedStatementError,
    NotNullViolationError,
    UndefinedColumnError,
    UndefinedTableError,
    UniqueViolationError,
)
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError, IntegrityError, NoResultFound, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import flag_modified
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from tracecat import config
from tracecat.audit.logger import audit_log
from tracecat.auth.types import Role
from tracecat.authz.controls import require_scope
from tracecat.case_types.references import CaseTypeReferenceKind, ensure_not_referenced
from tracecat.change_sets.service import ChangeSetService
from tracecat.change_sets.values import cap_value
from tracecat.content_pack.flag import content_pack_enabled
from tracecat.content_pack.types import BUILTIN_NAME_PREFIX
from tracecat.db.errors import find_db_error
from tracecat.db.locks import derive_lock_key_from_parts, pg_advisory_xact_lock
from tracecat.db.models import Table, TableColumn
from tracecat.exceptions import (
    TracecatConflictError,
    TracecatImportError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.identifiers import TableColumnID, TableID
from tracecat.identifiers.workflow import WorkspaceUUID
from tracecat.logger import logger
from tracecat.managed_resources.guard import (
    bypass_active,
    ensure_unmanaged,
    hold_for_customer_write,
)
from tracecat.pagination import (
    BaseCursorPaginator,
    CursorPaginatedResponse,
    CursorPaginationParams,
    PageParams,
    PaginationError,
    paginate,
)
from tracecat.query.compiler import compile_aggregation, compile_filter
from tracecat.query.execution import query_execution_context
from tracecat.search.types import SearchScope
from tracecat.service import BaseWorkspaceService
from tracecat.tables.common import (
    INTERNAL_COLUMN_PREFIX as INTERNAL_COLUMN_PREFIX,
)
from tracecat.tables.common import (
    ColumnHasDuplicateValuesError,
    coerce_boolean_value,
    coerce_integer_value,
    coerce_multi_select_value,
    coerce_numeric_value,
    coerce_select_value,
    coerce_to_date,
    coerce_to_utc_datetime,
    convert_value,
    is_valid_sql_type,
    normalize_column_options,
    prepare_default_value,
    sa_type_for_column,
    to_sql_clause,
)
from tracecat.tables.common import (
    is_internal_column_name as is_internal_column_name,
)
from tracecat.tables.common import (
    quote_identifier as quote_identifier,
)
from tracecat.tables.common import (
    sanitize_identifier as sanitize_identifier,
)
from tracecat.tables.common import (
    validate_identifier as validate_identifier,
)
from tracecat.tables.enums import SqlType, TableErrorCode, TableSchemaEventType
from tracecat.tables.exceptions import TableRowError
from tracecat.tables.exporter import CSVExporter
from tracecat.tables.importer import (
    CSVSchemaInferer,
    InferredCSVColumn,
    generate_table_name,
)
from tracecat.tables.query import TableFieldResolver
from tracecat.tables.row_changes import RowAudit, wrap_row_write
from tracecat.tables.schema_events import TableSchemaEventsService, changed
from tracecat.tables.schemas import (
    AggregateResponse,
    ColumnSnapshot,
    TableAggregateRequest,
    TableColumnCreate,
    TableColumnRead,
    TableColumnUpdate,
    TableCreate,
    TableRead,
    TableRowInsert,
    TableSnapshot,
    TableUpdate,
)
from tracecat.tables.search.service import TableSearchService
from tracecat.tables.triggers import (
    TableTriggerPlan,
    load_table_for_write,
    lock_rows,
    plan_table_triggers,
)
from tracecat.tables.types import ColumnSettings, TableSettings
from tracecat.triggers.enums import TableTriggerOperation
from tracecat.workspace_sync.enums import SyncResourceType

_RETRYABLE_DB_EXCEPTIONS = (
    InvalidCachedStatementError,
    InFailedSQLTransactionError,
)
_TABLE_ROW_READ_BATCH_SIZE = 5_000
_TABLE_SYSTEM_COLUMNS = frozenset({"id", "created_at", "updated_at"})
_UPDATED_AT_COLUMN = "updated_at"


def _updated_at_now() -> sa.FunctionElement[Any]:
    """Timestamp for row writes; later than ``created_at`` within a transaction."""
    return sa.func.statement_timestamp()


_MAX_BIND_PARAMETERS = 32_767
"""The most bind parameters asyncpg sends with one statement."""


def _bind_count(statement: sa.ClauseElement, dialect: sa.Dialect) -> int:
    """How many bind parameters a statement sends, with ``IN`` lists expanded."""
    compiled = statement.compile(
        dialect=dialect, compile_kwargs={"render_postcompile": True}
    )
    return len(compiled.construct_params() or {})


def _rows_per_statement(per_row: int, fixed: int) -> int:
    """How many rows one multi-row write may carry within asyncpg's limit.

    Args:
        per_row: The parameters each row binds.
        fixed: The parameters the rest of the statement binds, such as its
            trigger filters, however many rows it carries.
    """
    return max(1, (_MAX_BIND_PARAMETERS - fixed) // max(1, per_row))


def column_read(column: TableColumn, *, is_index: bool) -> TableColumnRead:
    """A column's definition as the tables API returns it."""
    return TableColumnRead(
        id=column.id,
        name=column.name,
        type=SqlType(column.type),
        nullable=column.nullable,
        default=column.default,
        is_index=is_index,
        options=column.options,
    )


def _column_definition(column: TableColumn, *, is_index: bool) -> TableColumnRead:
    """A column's definition as schema events store it, with a large default capped."""
    return column_read(column, is_index=is_index).model_copy(
        update={"default": cap_value(column.default)}
    )


def table_read(table: Table, index_columns: Collection[str]) -> TableRead:
    """A table with its columns as the tables API returns it.

    Args:
        table: The table, with its columns loaded.
        index_columns: The columns in its unique index (``get_index``).
    """
    return TableRead(
        id=table.id,
        name=table.name,
        audit_enabled=table.audit_enabled,
        columns=[
            column_read(column, is_index=column.name in index_columns)
            for column in table.columns
        ],
    )


DYNAMIC_WORKSPACE_TENANT_COLUMN = "__tc_workspace_id"
DYNAMIC_WORKSPACE_RLS_POLICY = "rls_policy_dynamic_workspace"
RLS_WORKSPACE_VAR = "app.current_workspace_id"
RLS_BYPASS_VAR = "app.rls_bypass"
RLS_BYPASS_ON = "on"
SYSTEM_VISIBLE_COLUMN_NAMES: tuple[str, ...] = ("id", "created_at", "updated_at")


async def assign_dynamic_owner(
    conn: AsyncConnection,
    object_type: Literal["SCHEMA", "TABLE"],
    quoted_name: str,
) -> None:
    """Give a dynamic schema or table to ``TRACECAT__DB_DYNAMIC_OWNER_ROLE``.

    No-op when the setting is empty, or when the role doesn't exist or the
    login can't act as it (no role setup yet: the creator keeps ownership and
    the next ``tracecat.db.roles upgrade`` moves the object).
    Uses ``ALTER ... OWNER`` rather than ``SET ROLE``: the owner role has no
    DML grants on ``public``, so later writes in the same transaction would
    fail under ``SET ROLE``. The caller keeps owner rights through its
    membership in the owner role.
    """
    if not (role_name := config.TRACECAT__DB_DYNAMIC_OWNER_ROLE):
        return
    owner = conn.dialect.identifier_preparer.quote(role_name)
    # The caller keeps working in the handed-over schema through inherited
    # privileges (USAGE). ALTER SCHEMA ... OWNER TO needs CREATE on the database
    # for the new owner, and SET on the role from PG 16 (membership before,
    # which USAGE implies). CASE, not AND: the 'SET' privilege type only exists
    # from PG 16.
    exists, usable = (
        (
            await conn.execute(
                sa.text(
                    "SELECT r.oid IS NOT NULL, r.oid IS NOT NULL"
                    " AND pg_catalog.pg_has_role(current_user, r.oid, 'USAGE')"
                    " AND pg_catalog.has_database_privilege("
                    "r.oid, pg_catalog.current_database(), 'CREATE') AND CASE"
                    " WHEN pg_catalog.current_setting('server_version_num')::int < 160000"
                    " THEN true"
                    " ELSE pg_catalog.pg_has_role(current_user, r.oid, 'SET') END"
                    " FROM (SELECT pg_catalog.to_regrole(:role) AS oid) AS r"
                ),
                {"role": owner},
            )
        )
        .tuples()
        .one()
    )
    if not exists:
        logger.debug(
            "Dynamic owner role does not exist yet; keeping the creating role",
            role=role_name,
        )
        return
    if not usable:
        logger.warning(
            "This login can't act as the dynamic owner role; keeping the creating role",
            role=role_name,
        )
        return
    # Both names go through the context: DDL %-formats the statement.
    await conn.execute(
        sa.DDL(
            f"ALTER {object_type} %(name)s OWNER TO %(owner)s",
            {"name": quoted_name, "owner": owner},
        )
    )


def _column_settings(column: TableColumn) -> ColumnSettings:
    """A column's settings by name, for diffing an update into schema events."""
    return {
        "name": column.name,
        "type": column.type,
        "nullable": column.nullable,
        "default": column.default,
        "options": column.options,
    }


def visible_column_names(column_names: Sequence[str]) -> list[str]:
    """Build the API-facing column order for dynamic table row payloads."""
    visible_names: list[str] = list(SYSTEM_VISIBLE_COLUMN_NAMES)
    seen_lower: set[str] = {
        column_name.lower() for column_name in SYSTEM_VISIBLE_COLUMN_NAMES
    }
    for column_name in column_names:
        if is_internal_column_name(column_name):
            continue
        if (normalized_name := column_name.lower()) in seen_lower:
            continue
        visible_names.append(column_name)
        seen_lower.add(normalized_name)
    return visible_names


def visible_column_clauses(column_names: Sequence[str]) -> list[sa.ColumnClause]:
    """Return SQLAlchemy column clauses for API-facing row payloads."""
    return [
        sa.column(column_name) for column_name in visible_column_names(column_names)
    ]


async def _execute_row_write[T](
    operation: Awaitable[T], column_names: Collection[str]
) -> T:
    """Translate known row input errors without exposing SQL or submitted values.

    Unknown NOT NULL columns and constraint types remain server errors.
    """
    error: TableRowError | None = None
    try:
        return await operation
    except DBAPIError as exc:
        cause: BaseException | None = exc.orig
        while cause is not None:
            if isinstance(cause, NotNullViolationError):
                column_name = cause.as_dict().get("column_name")
                if column_name in column_names:
                    error = TableRowError(
                        "null_not_allowed",
                        f"Column '{column_name}' cannot be null.",
                        column=column_name,
                    )
                break
            if isinstance(cause, UniqueViolationError):
                error = TableRowError(
                    "duplicate_value", "A value already exists in a unique column."
                )
                break
            if isinstance(cause, CardinalityViolationError):
                error = TableRowError(
                    "duplicate_value",
                    "Rows in an upsert batch must have distinct unique column values.",
                )
                break
            if isinstance(cause, DataError):
                error = TableRowError(
                    "invalid_value",
                    "A row contains a value that is invalid for its column type.",
                )
                break
            cause = cause.__cause__
        if error is None:
            raise
    # Raise outside the handler so raw database values are not retained in the
    # exception context consumed by workflow and observability code.
    assert error is not None
    raise error


def _column_ddl_errors[**P, T](
    method: Callable[P, Awaitable[T]],
) -> Callable[P, Awaitable[T]]:
    """Report column changes that existing rows reject as client errors."""

    @functools.wraps(method)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
        try:
            return await method(*args, **kwargs)
        except DBAPIError as exc:
            if find_db_error(exc, UndefinedColumnError):
                raise TracecatNotFoundError("Column not found") from exc
            if find_db_error(exc, NotNullViolationError):
                raise ValueError(
                    "Column cannot be required while existing rows contain null values"
                ) from exc
            if find_db_error(exc, DatatypeMismatchError):
                raise ValueError(
                    "Column type is incompatible with the requested change"
                ) from exc
            raise

    return wrapper


# Tries to lock a table for deletion while concurrent renames move it.
_LOCK_FOR_DELETE_ATTEMPTS = 3


class BaseTablesService(BaseWorkspaceService):
    """Service for managing user-defined tables."""

    service_name = "tables"

    def __init__(self, session: AsyncSession, role: Role | None = None):
        super().__init__(session, role)
        self.ws_uuid = WorkspaceUUID.new(self.workspace_id)
        self.search = TableSearchService(
            session, SearchScope(self.organization_id, self.workspace_id)
        )
        self.schema_events = TableSchemaEventsService(session, self.role)

    def _sanitize_identifier(self, identifier: str) -> str:
        """Normalize a stored identifier to its physical SQL name."""
        return sanitize_identifier(identifier)

    def _resolve_external_column_name(self, table: Table, column_name: str) -> str:
        """Resolve an external column name against metadata without aliasing invalid names."""
        column_names = {column.name for column in table.columns} | _TABLE_SYSTEM_COLUMNS
        if column_name in column_names:
            return column_name

        normalized_name = validate_identifier(column_name)
        if normalized_name in column_names:
            return normalized_name

        raise ValueError(
            f"Column '{column_name}' does not exist in table '{table.name}'"
        )

    def _lookup_conditions(
        self,
        table: Table,
        columns: Sequence[str],
        values: Sequence[Any],
    ) -> list[sa.ColumnElement[bool]]:
        """Build typed equality predicates for column/value lookups.

        Values arrive as JSON, so strings must be bound with the target column's
        SQL type (e.g. ``uuid`` for ``id``) or PostgreSQL rejects the comparison.
        """
        column_types = {column.name: column.type for column in table.columns}
        conditions: list[sa.ColumnElement[bool]] = []
        for index, (column_name, value) in enumerate(zip(columns, values, strict=True)):
            resolved_name = self._resolve_external_column_name(table, column_name)
            col = sa.column(self._sanitize_identifier(resolved_name))
            if value is None:
                conditions.append(col.is_(None))
                continue
            bind_key = f"lookup_{index}"
            match resolved_name:
                case "id":
                    try:
                        coerced_id = (
                            value if isinstance(value, UUID) else UUID(str(value))
                        )
                    except ValueError as exc:
                        raise ValueError(
                            f"Column 'id' expects a UUID, got {value!r}"
                        ) from exc
                    param = sa.bindparam(bind_key, coerced_id, type_=sa.Uuid())
                case "created_at" | "updated_at":
                    try:
                        coerced_ts = coerce_to_utc_datetime(value)
                    except TypeError as exc:
                        raise ValueError(str(exc)) from exc
                    param = sa.bindparam(
                        bind_key, coerced_ts, type_=sa.TIMESTAMP(timezone=True)
                    )
                case _:
                    try:
                        param = to_sql_clause(
                            value, bind_key, SqlType(column_types[resolved_name])
                        )
                    except TypeError as exc:
                        raise ValueError(str(exc)) from exc
            conditions.append(col == param)
        return conditions

    async def _lock_batch_writes(self, table: Table) -> None:
        """Run multi-row writes to existing rows of one table one at a time.

        Row writers share the workspace lock, so two multi-row writes that
        touch the same rows in a different order would deadlock on them.
        Batch upserts, updates and deletes take this lock after the table is
        resolved in the caller's workspace; single-row writes don't need it.
        """
        await pg_advisory_xact_lock(
            self.session,
            derive_lock_key_from_parts("tracecat.tables.batch_write", str(table.id)),
        )

    async def _table_for_write(
        self, table_id: UUID, *operations: TableTriggerOperation
    ) -> tuple[Table, TableTriggerPlan | None]:
        """Read a table for a row write, with the triggers the write may fire.

        The same statements as ``self.search.table``: the table's triggers
        come back in the table's row. The plan is None, and nothing else is
        read, when the table has no online trigger for the operations.
        """
        table, online = await load_table_for_write(
            self.session, self.workspace_id, table_id, operations
        )
        return table, await plan_table_triggers(self, table, online)

    async def _row_audit(self, table: Table) -> RowAudit | None:
        """Where a write to the table records its changes; None if it doesn't.

        Reads ``table.audit_enabled`` from the table the write already loaded,
        and the transaction's change set (written with the next flush).
        """
        if not (config.TRACECAT__TABLE_ROW_AUDIT_ENABLED and table.audit_enabled):
            return None
        change_set = await ChangeSetService(self.session, self.role).current()
        return RowAudit(
            workspace_id=self.workspace_id,
            table_id=table.id,
            change_set_id=change_set.id,
            human=change_set.human,
        )

    async def _with_old_rows(
        self,
        write: sa.Insert | sa.Update,
        table: Table,
        table_obj: sa.TableClause,
        target: sa.ColumnElement[bool],
        *,
        plan: TableTriggerPlan | None,
        audit: RowAudit | None,
        compared: Sequence[str],
        output: Sequence[str] | None = None,
        upsert: bool = False,
    ) -> sa.Select[Any]:
        """Wrap an update or upsert so it records its changes, if anything records them.

        With triggers or history, the rows the write may change are locked
        first, so the write's own read of the old rows sees the values it
        replaces.

        Args:
            write: An update or upsert returning the table's visible columns.
            target: The rows it may change.
            compared: The columns it sets.
            output: The columns the statement returns; all visible ones if None.
        """
        if plan is not None or audit is not None:
            # Same error translation as the write: the lock binds the same values.
            await _execute_row_write(
                lock_rows(self.session, table_obj, target),
                [column.name for column in table.columns],
            )
        return self._wrap_with_old_rows(
            write,
            table,
            table_obj,
            target,
            plan=plan,
            audit=audit,
            compared=compared,
            output=output,
            upsert=upsert,
        )

    def _wrap_with_old_rows(
        self,
        write: sa.Insert | sa.Update,
        table: Table,
        table_obj: sa.TableClause,
        target: sa.ColumnElement[bool],
        *,
        plan: TableTriggerPlan | None,
        audit: RowAudit | None,
        compared: Sequence[str],
        output: Sequence[str] | None = None,
        upsert: bool = False,
    ) -> sa.Select[Any]:
        """``_with_old_rows`` without the lock: the caller has locked the rows."""
        visible = visible_column_names([column.name for column in table.columns])
        old_rows = (
            select(*self._visible_columns(table)).select_from(table_obj).where(target)
        )
        return wrap_row_write(
            write,
            output=visible if output is None else output,
            plan=plan,
            audit=audit,
            old_rows=old_rows,
            compared=compared,
            upsert=upsert,
        )

    def _get_schema_name(self, workspace_id: WorkspaceUUID | None = None) -> str:
        """Generate the schema name for a workspace."""
        ws_id = workspace_id or self.ws_uuid
        # Using double quotes to allow dots in schema name
        return f"tables_{ws_id.short()}"

    @staticmethod
    def _live_column(table: Table, column_id: TableColumnID) -> TableColumn:
        """Find a column in metadata re-read under the search lock.

        The caller may have loaded the column before a concurrent rename or
        delete committed, so look it up by id in the fresh table.
        """
        column = next((c for c in table.columns if c.id == column_id), None)
        if column is None:
            raise TracecatNotFoundError("Column not found")
        return column

    def _full_table_name(
        self, table_name: str, workspace_id: WorkspaceUUID | None = None
    ) -> str:
        """Get the full table name for a table."""
        schema_name = self._get_schema_name(workspace_id)
        sanitized_table_name = self._sanitize_identifier(table_name)
        return f'"{schema_name}"."{sanitized_table_name}"'

    async def lock_for_delete(self, table: Table) -> None:
        """Take the locks deleting a table needs, before any other lock it takes.

        First the workspace's search lock, exclusive, as ``delete_table`` takes
        it: row writes take it shared before the table, so taking the table
        first could deadlock with one. Then ACCESS EXCLUSIVE on the table,
        which ``DROP TABLE`` needs, before its metadata row, the order a case
        row link uses. The table lock is taken by the table's current name: if
        a rename commits between reading the name and taking the lock, the old
        name is gone, so this reads the name again and retries. Once held, no
        rename can happen until the delete commits.

        Args:
            table: The table about to be deleted.

        Raises:
            TracecatNotFoundError: If the table is gone.
        """
        await self.search.lock_scope()
        for _ in range(_LOCK_FOR_DELETE_ATTEMPTS):
            name = await self.session.scalar(
                select(Table.name).where(
                    Table.workspace_id == self.workspace_id, Table.id == table.id
                )
            )
            if name is None:
                raise TracecatNotFoundError(f"Table {table.id} not found")
            try:
                async with self.session.begin_nested():
                    conn = await self.session.connection()
                    await conn.execute(
                        sa.text(
                            f"LOCK TABLE {self._full_table_name(name)} "
                            "IN ACCESS EXCLUSIVE MODE"
                        )
                    )
                return
            except ProgrammingError as exc:
                if find_db_error(exc, UndefinedTableError) is None:
                    raise
        raise TracecatConflictError(
            f"Table {table.id} kept being renamed while it was being deleted"
        )

    def _workspace_tenant_default_sql(self) -> sa.TextClause:
        """Build the server default expression for the tenant column."""
        return sa.text(f"'{self.ws_uuid}'::uuid")

    def _visible_columns(self, table: Table) -> list[sa.ColumnClause]:
        """Column list for API-facing queries, excluding internal columns."""
        return visible_column_clauses([c.name for c in table.columns])

    def _assert_user_column_name_allowed(self, column_name: str) -> None:
        """Reject operations on internal/system-managed column names."""
        if is_internal_column_name(column_name):
            raise ValueError(f"Column {column_name} is reserved for internal use")

    async def _enable_workspace_rls_for_physical_table(
        self, conn: AsyncConnection, full_table_name: str
    ) -> None:
        """Enable workspace RLS policy on a dynamic physical table."""
        policy_expr = (
            f"current_setting('{RLS_BYPASS_VAR}', true) = '{RLS_BYPASS_ON}' "
            f'OR "{DYNAMIC_WORKSPACE_TENANT_COLUMN}" = '
            f"NULLIF(current_setting('{RLS_WORKSPACE_VAR}', true), '')::uuid"
        )
        await conn.execute(
            sa.DDL("ALTER TABLE %s ENABLE ROW LEVEL SECURITY", full_table_name)
        )
        # FORCE so the policy also applies when the app role owns the table.
        await conn.execute(
            sa.DDL("ALTER TABLE %s FORCE ROW LEVEL SECURITY", full_table_name)
        )
        await conn.execute(
            sa.DDL(
                f"DROP POLICY IF EXISTS {DYNAMIC_WORKSPACE_RLS_POLICY} ON %s",
                full_table_name,
            )
        )
        await conn.execute(
            sa.DDL(
                f"""
                CREATE POLICY {DYNAMIC_WORKSPACE_RLS_POLICY} ON %s
                    FOR ALL
                    USING ({policy_expr})
                    WITH CHECK ({policy_expr})
                """,
                full_table_name,
            )
        )

    async def _find_unique_table_name(self, base_name: str) -> str:
        """Find a unique table name by appending numeric suffixes if required."""
        candidate = base_name
        suffix = 1
        while True:
            try:
                await self.get_table_by_name(candidate)
            except TracecatNotFoundError:
                return candidate
            candidate = f"{base_name}_{suffix}"
            suffix += 1

    def _normalize_options_for_type(
        self, sql_type: SqlType, options: list[str] | None
    ) -> list[str] | None:
        # Only SELECT and MULTI_SELECT types support options
        if sql_type not in (SqlType.SELECT, SqlType.MULTI_SELECT):
            if options:
                raise ValueError(
                    "Options are only supported for SELECT or MULTI_SELECT"
                )
            return None

        # For SELECT/MULTI_SELECT, normalize and validate options
        normalized = normalize_column_options(options)
        if not normalized:
            raise ValueError(
                "SELECT and MULTI_SELECT columns must define at least one option"
            )
        return normalized

    def _coerce_value_for_column(
        self, sql_type: SqlType, value: Any, options: list[str] | None
    ) -> Any:
        if value is None:
            return None
        if sql_type is SqlType.SELECT:
            return coerce_select_value(value, options=options)
        if sql_type is SqlType.MULTI_SELECT:
            return coerce_multi_select_value(value, options=options)
        return value

    def _normalize_row_inputs(
        self, table: Table, data: dict[str, Any], *, inserting: bool = False
    ) -> dict[str, Any]:
        """Validate row fields and coerce values without exposing rejected data."""
        if inserting:
            for column in table.columns:
                if (
                    not column.nullable
                    and column.default is None
                    and column.name not in data
                ):
                    raise TableRowError(
                        "missing_required_column",
                        f"Required column '{column.name}' is missing.",
                        column=column.name,
                    )

        column_index = {column.name: column for column in table.columns}
        normalised: dict[str, Any] = {}
        for column_name, value in data.items():
            column = column_index.get(column_name)
            if column is None:
                raise TableRowError(
                    "unknown_column",
                    f"Column '{column_name}' does not exist.",
                    column=column_name,
                )
            if value is None:
                if not column.nullable:
                    raise TableRowError(
                        "null_not_allowed",
                        f"Column '{column_name}' cannot be null.",
                        column=column_name,
                    )
                normalised[column_name] = None
                continue

            sql_type = SqlType(column.type)
            invalid = False
            try:
                if sql_type in (SqlType.SELECT, SqlType.MULTI_SELECT):
                    value = self._coerce_value_for_column(
                        sql_type, value, column.options
                    )
                elif sql_type is SqlType.TIMESTAMPTZ:
                    value = coerce_to_utc_datetime(value)
                elif sql_type is SqlType.INTEGER:
                    value = coerce_integer_value(value)
                elif sql_type is SqlType.NUMERIC:
                    value = coerce_numeric_value(value)
                elif sql_type is SqlType.DATE:
                    value = coerce_to_date(value)
                elif sql_type is SqlType.BOOLEAN:
                    value = coerce_boolean_value(value)
                elif sql_type is SqlType.JSONB:
                    # PostgreSQL rejects non-finite numbers in JSONB values.
                    json.dumps(value, allow_nan=False)
            except (ValueError, TypeError, OverflowError):
                invalid = True
            if invalid:
                raise TableRowError(
                    "invalid_value",
                    f"Column '{column_name}' requires a valid {sql_type.value} value.",
                    column=column_name,
                )
            normalised[column_name] = value
        return normalised

    def _sa_type_for_column(self, sql_type: SqlType) -> sa.types.TypeEngine[Any]:
        """Map SqlType to SQLAlchemy column types for safe binding."""
        return sa_type_for_column(sql_type)

    async def list_tables(self) -> Sequence[Table]:
        """List all lookup tables for a workspace.

        Args:
            workspace_id: The ID of the workspace to list tables for

        Returns:
            A sequence of LookupTable objects for the given workspace

        Raises:
            ValueError: If the workspace ID is invalid
        """
        statement = select(Table).where(Table.workspace_id == self.ws_uuid)
        result = await self.session.execute(statement)
        return result.scalars().all()

    async def get_table(
        self,
        table_id: TableID,
        *,
        populate_existing: bool = False,
    ) -> Table:
        """Get a lookup table by ID."""
        statement = (
            select(Table)
            .options(selectinload(Table.columns))
            .where(
                Table.workspace_id == self.ws_uuid,
                Table.id == table_id,
            )
        )
        if populate_existing:
            statement = statement.execution_options(populate_existing=True)
        result = await self.session.execute(statement)
        table = result.scalars().first()
        if table is None:
            raise TracecatNotFoundError("Table not found")

        return table

    async def get_index(self, table: Table) -> list[str]:
        """Get columns with supported, immediate unique lookup indexes."""
        indexes = await self._get_unique_indexes(table)
        return [column for _, column, immediate in indexes if immediate]

    async def _get_unique_indexes(
        self, table: Table
    ) -> Sequence[tuple[str, str, bool]]:
        """Find plain single-key unique indexes and their enforcement mode.

        Deferrable constraints are retained only to detect conflicting upsert
        arbiters. PostgreSQL column inference can select them alongside an
        immediate index, even though ON CONFLICT cannot use them.
        """
        conn = await self.session.connection()
        result = await conn.execute(
            sa.text(
                """
                SELECT index_relation.relname, attribute.attname, index.indimmediate
                FROM pg_catalog.pg_index AS index
                JOIN pg_catalog.pg_class AS table_relation
                    ON table_relation.oid = index.indrelid
                JOIN pg_catalog.pg_namespace AS namespace
                    ON namespace.oid = table_relation.relnamespace
                JOIN pg_catalog.pg_class AS index_relation
                    ON index_relation.oid = index.indexrelid
                JOIN pg_catalog.pg_attribute AS attribute
                    ON attribute.attrelid = index.indrelid
                    AND attribute.attnum = index.indkey[0]
                WHERE namespace.nspname = :schema_name
                    AND table_relation.relname = :table_name
                    AND index.indisunique
                    AND (NOT index.indisprimary OR NOT index.indimmediate)
                    AND NOT index.indisexclusion
                    AND index.indisvalid
                    AND index.indisready
                    AND index.indislive
                    AND index.indnkeyatts = 1
                    AND (index.indnatts = 1 OR NOT index.indimmediate)
                    AND index.indexprs IS NULL
                    AND index.indpred IS NULL
                ORDER BY index_relation.relname
                """
            ),
            {"schema_name": self._get_schema_name(), "table_name": table.name},
        )
        return result.tuples().all()

    async def _get_upsert_index(self, table: Table) -> list[str]:
        """Resolve the supported unique column used by both upsert paths."""
        indexes = await self._get_unique_indexes(table)
        index_names = [column for _, column, immediate in indexes if immediate]
        if not index_names:
            raise ValueError("Table must have at least one unique index for upsert")
        if len(index_names) > 1:
            raise ValueError(
                "Table cannot have multiple unique indexes. This is an unexpected error. Please contact support."
            )
        if any(
            not immediate and column in index_names for _, column, immediate in indexes
        ):
            raise ValueError(
                "Cannot upsert on a column with a deferrable unique constraint"
            )
        return index_names

    async def get_table_by_name(self, table_name: str) -> Table:
        """Get a lookup table by name.

        Args:
            table_name: The name of the table to get

        Returns:
            The requested Table

        Raises:
            ValueError: If the provided table name is not a valid external identifier
            TracecatNotFoundError: If the table does not exist
        """
        statement = select(Table).where(
            Table.workspace_id == self.ws_uuid,
            Table.name == table_name,
        )
        result = await self.session.execute(statement)
        table = result.scalars().first()
        if table is not None:
            return table

        normalized_name = validate_identifier(table_name)
        if normalized_name == table_name:
            raise TracecatNotFoundError(f"Table '{table_name}' not found")

        statement = select(Table).where(
            Table.workspace_id == self.ws_uuid,
            Table.name == normalized_name,
        )
        result = await self.session.execute(statement)
        table = result.scalars().first()
        if table is None:
            raise TracecatNotFoundError(f"Table '{table_name}' not found")
        return table

    async def count_rows(self, table: Table) -> int:
        """Return the number of rows in a table."""
        conn = await self.session.connection()
        result = await conn.execute(
            sa.text(f"SELECT count(*) FROM {self._full_table_name(table.name)}")
        )
        return int(result.scalar_one())

    async def _ensure_schema_unmanaged(self, table_id: UUID) -> None:
        """Refuse a schema change to a managed table; rows stay writable.

        Raises:
            ManagedResourceLockedError: The table is managed.
        """
        await ensure_unmanaged(
            self.session,
            workspace_id=self.workspace_id,
            resource_type=SyncResourceType.TABLE,
            local_id=table_id,
        )

    @audit_log(resource_type="table", action="create")
    async def create_table(
        self, params: TableCreate, *, folder_id: UUID | None = None
    ) -> Table:
        """Create a new lookup table.

        Args:
            params: Parameters for creating the table

        Returns:
            The created Table metadata object

        Raises:
            TracecatAuthorizationError: If user lacks required permissions
            ValueError: If table name is invalid
        """
        schema_name = self._get_schema_name(self.ws_uuid)
        table_name = validate_identifier(params.name)
        if (
            content_pack_enabled()
            and not bypass_active()
            and table_name.startswith(BUILTIN_NAME_PREFIX)
        ):
            raise TracecatValidationError(
                f"Table name '{table_name}' uses the reserved "
                f"'{BUILTIN_NAME_PREFIX}' prefix for built-in resources",
                detail={
                    "code": TableErrorCode.RESERVED_BUILTIN_PREFIX.value,
                    "prefix": BUILTIN_NAME_PREFIX,
                },
            )
        await hold_for_customer_write(self.session, self.workspace_id)

        # Create schema if it doesn't exist
        conn = await self.session.connection()
        await conn.execute(sa.DDL('CREATE SCHEMA IF NOT EXISTS "%s"', schema_name))
        await assign_dynamic_owner(conn, "SCHEMA", f'"{schema_name}"')

        # Define table using SQLAlchemy schema objects
        new_table = sa.Table(
            table_name,
            sa.MetaData(),
            sa.Column(
                "id",
                sa.UUID,
                primary_key=True,
                server_default=sa.text("gen_random_uuid()"),
            ),
            sa.Column(
                "created_at",
                sa.TIMESTAMP(timezone=True),
                nullable=False,
                server_default=sa.text("now()"),
            ),
            sa.Column(
                "updated_at",
                sa.TIMESTAMP(timezone=True),
                nullable=False,
                server_default=sa.text("now()"),
            ),
            sa.Column(
                DYNAMIC_WORKSPACE_TENANT_COLUMN,
                sa.UUID,
                nullable=False,
                server_default=self._workspace_tenant_default_sql(),
            ),
            schema=schema_name,
        )

        self.logger.info(
            "Creating table", table_name=table_name, schema_name=schema_name
        )

        # Create the physical table
        await conn.run_sync(new_table.create)
        full_table_name = self._full_table_name(table_name)
        await assign_dynamic_owner(conn, "TABLE", full_table_name)
        await self._enable_workspace_rls_for_physical_table(conn, full_table_name)

        # Create metadata entry
        table = Table(workspace_id=self.ws_uuid, name=table_name, folder_id=folder_id)
        self.session.add(table)
        await self.session.flush()

        columns = (
            await self._add_initial_columns(conn, table, params.columns)
            if params.columns
            else []
        )
        # Recorded before the unique index, which records its own change.
        await self.schema_events.record(
            table.id,
            TableSchemaEventType.TABLE_CREATED,
            TableSnapshot(
                name=table.name,
                columns=[
                    _column_definition(column, is_index=False) for column in columns
                ],
            ),
        )
        index_columns = [
            column.name
            for column, column_params in zip(columns, params.columns, strict=True)
            if column_params.is_index
        ]
        if index_columns:
            await self.session.refresh(table, ["columns"])
        for column_name in index_columns:
            await self.create_unique_index(table, column_name)
        return table

    async def _add_initial_columns(
        self,
        conn: AsyncConnection,
        table: Table,
        columns: Sequence[TableColumnCreate],
    ) -> list[TableColumn]:
        """Add a new table's columns with one ALTER TABLE and one flush.

        The table's own create audit and schema events cover these columns,
        so they are not recorded one by one. Unique indexes are left to the
        caller. It skips the workspace search lock: the table is invisible to
        other transactions until commit, so it cannot have a search
        collection yet.

        Returns:
            The new columns, in the order given.
        """
        prepared = [self._prepare_column(table, params) for params in columns]
        self.session.add_all(column for column, _ in prepared)
        add_clauses = ", ".join(
            f"ADD COLUMN {column_def}" for _, column_def in prepared
        )
        await conn.execute(
            sa.DDL(
                "ALTER TABLE %s %s", (self._full_table_name(table.name), add_clauses)
            )
        )
        await self.session.flush()
        return [column for column, _ in prepared]

    @audit_log(resource_type="table", action="update")
    async def update_table(self, table: Table, params: TableUpdate) -> Table:
        """Update a lookup table."""
        await self._ensure_schema_unmanaged(table.id)
        await self.search.for_table(table.id)
        table = await self.search.table(table.id)
        # We need to update the table name in the physical table
        set_fields = params.model_dump(exclude_unset=True, exclude_none=True)
        if (new_name := set_fields.get("name")) and new_name != table.name:
            await ensure_not_referenced(
                self.session, self.workspace_id, CaseTypeReferenceKind.TABLE, table.name
            )
        if new_name := set_fields.get("name"):
            sanitized_new_name = validate_identifier(new_name)
            if (
                content_pack_enabled()
                and not bypass_active()
                and sanitized_new_name != table.name
                and sanitized_new_name.startswith(BUILTIN_NAME_PREFIX)
            ):
                raise TracecatValidationError(
                    f"Table name '{sanitized_new_name}' uses the reserved "
                    f"'{BUILTIN_NAME_PREFIX}' prefix for built-in resources",
                    detail={
                        "code": TableErrorCode.RESERVED_BUILTIN_PREFIX.value,
                        "prefix": BUILTIN_NAME_PREFIX,
                    },
                )
            try:
                conn = await self.session.connection()
                old_full_table_name = self._full_table_name(table.name)
                await conn.execute(
                    sa.DDL(
                        "ALTER TABLE %s RENAME TO %s",
                        (old_full_table_name, sanitized_new_name),
                    )
                )
            except ProgrammingError as e:
                self.logger.error(
                    "Error renaming table",
                    error=e,
                    table=table.name,
                    new_name=params.name,
                )
                raise
            set_fields["name"] = sanitized_new_name
        old_settings: TableSettings = {}
        new_settings: TableSettings = {}
        if "name" in set_fields:
            old_settings["name"] = table.name
            new_settings["name"] = set_fields["name"]
            table.name = set_fields["name"]
        if "audit_enabled" in set_fields:
            old_settings["audit_enabled"] = table.audit_enabled
            new_settings["audit_enabled"] = set_fields["audit_enabled"]
            table.audit_enabled = set_fields["audit_enabled"]
        change = changed(old_settings, new_settings)

        if change is not None:
            await self.schema_events.record(
                table.id, TableSchemaEventType.TABLE_UPDATED, change
            )
        await self.session.flush()
        return table

    @audit_log(resource_type="table", action="delete")
    async def delete_table(self, table: Table) -> None:
        """Delete a lookup table."""
        await self._ensure_schema_unmanaged(table.id)
        await ensure_not_referenced(
            self.session, self.workspace_id, CaseTypeReferenceKind.TABLE, table.name
        )
        collection = await self.search.for_table(table.id)
        table = await self.search.table(table.id)
        if collection is not None:
            await self.search.tombstone_collection(collection.id)
        index_columns = await self.get_index(table)
        await self.schema_events.record(
            table.id,
            TableSchemaEventType.TABLE_DELETED,
            TableSnapshot(
                name=table.name,
                columns=[
                    _column_definition(column, is_index=column.name in index_columns)
                    for column in table.columns
                ],
            ),
        )
        # Delete the metadata first
        await self.session.delete(table)

        # Drop the actual table
        full_table_name = self._full_table_name(table.name)
        conn = await self.session.connection()
        await conn.execute(sa.DDL("DROP TABLE IF EXISTS %s", full_table_name))
        await self.session.flush()

    """Columns"""

    async def get_column(
        self, table_id: TableID, column_id: TableColumnID
    ) -> TableColumn:
        """Get a column by ID."""
        statement = (
            select(TableColumn)
            .join(Table, Table.id == TableColumn.table_id)
            .options(
                selectinload(TableColumn.table).selectinload(Table.columns),
            )
            .where(
                TableColumn.table_id == table_id,
                TableColumn.id == column_id,
                Table.workspace_id == self.workspace_id,
            )
        )
        result = await self.session.execute(statement)
        column = result.scalars().first()
        if column is None:
            raise TracecatNotFoundError("Column not found")
        return column

    @_column_ddl_errors
    @audit_log(resource_type="table_column", action="create")
    async def create_column(
        self, table: Table, params: TableColumnCreate
    ) -> TableColumn:
        """Add a new column to an existing table.

        Args:
            table: The table to add the column to
            params: Parameters for the new column

        Returns:
            The created TableColumn metadata object

        Raises:
            ValueError: If the column type is invalid

        Note:
            Takes no workspace search lock. A transaction that later takes that
            lock exclusively must call ``search.lock_scope()`` first; see
            ``tracecat.search.service``.
        """
        await self._ensure_schema_unmanaged(table.id)
        column, column_def_str = self._prepare_column(table, params)
        # No workspace search lock: a column can't be selected for search before
        # it commits, and ALTER TABLE already makes this table's writers wait.
        self.session.add(column)

        # Add the column to the physical table
        conn = await self.session.connection()
        await conn.execute(
            sa.DDL(
                "ALTER TABLE %s ADD COLUMN %s",
                (self._full_table_name(table.name), column_def_str),
            )
        )

        await self.session.flush()
        # Recorded before the unique index, which records its own change.
        await self.schema_events.record(
            table.id,
            TableSchemaEventType.COLUMN_CREATED,
            ColumnSnapshot(column=_column_definition(column, is_index=False)),
        )
        if params.is_index:
            await self.session.refresh(table, ["columns"])
            await self.create_unique_index(table, column.name)
        return column

    def _prepare_column(
        self, table: Table, params: TableColumnCreate
    ) -> tuple[TableColumn, str]:
        """Validate a new column and build its metadata row and DDL definition.

        Returns:
            The unsaved column metadata row and its ``ADD COLUMN`` definition.

        Raises:
            ValueError: If the column name or type is invalid
        """
        self._assert_user_column_name_allowed(params.name)
        column_name = validate_identifier(params.name)

        if not is_valid_sql_type(params.type):
            raise ValueError(f"Invalid type: {params.type}")
        sql_type = SqlType(params.type)
        normalized_options = self._normalize_options_for_type(sql_type, params.options)

        # Handle default value based on type
        default_value = params.default
        rendered_default = None
        if default_value is not None:
            default_value, rendered_default = prepare_default_value(
                sql_type, default_value
            )
        column = TableColumn(
            table_id=table.id,
            name=column_name,
            type=sql_type.value,
            nullable=params.nullable,
            default=default_value,
            options=normalized_options,
        )

        # Map SELECT -> TEXT, MULTI_SELECT -> JSONB for physical storage
        if sql_type is SqlType.SELECT:
            column_type_sql = SqlType.TEXT.value
        elif sql_type is SqlType.MULTI_SELECT:
            column_type_sql = SqlType.JSONB.value
        else:
            # Map INTEGER to BIGINT for larger integer support
            column_type_sql = (
                "BIGINT" if sql_type == SqlType.INTEGER else sql_type.value
            )
        column_def = [f"{quote_identifier(column_name)} {column_type_sql}"]
        if not params.nullable:
            column_def.append("NOT NULL")
        if rendered_default is not None:
            column_def.append(f"DEFAULT {rendered_default}")
        return column, " ".join(column_def)

    @_column_ddl_errors
    @audit_log(resource_type="table_column", action="update")
    async def update_column(
        self,
        column: TableColumn,
        params: TableColumnUpdate,
    ) -> TableColumn:
        """Update a column in an existing table.

        Args:
            column: The column to update
            params: Parameters for updating the column

        Returns:
            The updated TableColumn metadata object

        Raises:
            ValueError: If the column type is invalid
            ProgrammingError: If the database operation fails
        """
        await self._ensure_schema_unmanaged(column.table_id)
        collection = await self.search.for_table(column.table_id)
        table = await self.search.table(column.table_id)
        column = self._live_column(table, column.id)
        set_fields = params.model_dump(exclude_unset=True)
        self._assert_user_column_name_allowed(column.name)
        if "name" in set_fields:
            if (requested_name := set_fields["name"]) is None:
                set_fields.pop("name")
            else:
                self._assert_user_column_name_allowed(requested_name)
        full_table_name = self._full_table_name(table.name)
        conn = await self.session.connection()
        is_index = set_fields.pop("is_index", None)
        requested_options = set_fields.pop("options", None)
        before = _column_settings(column)

        if is_index is True:
            await self.create_unique_index(table, column.name)
        elif is_index is False:
            await self.drop_unique_index(table, column.name)

        # Handle options for SELECT/MULTI_SELECT columns
        target_type = (
            SqlType(set_fields["type"])
            if "type" in set_fields
            else SqlType(column.type)
        )
        if requested_options is not None:
            normalized_options = self._normalize_options_for_type(
                target_type, requested_options
            )
            set_fields["options"] = normalized_options
        elif "type" in set_fields:
            if (
                target_type in (SqlType.SELECT, SqlType.MULTI_SELECT)
                and not column.options
            ):
                raise ValueError(
                    "SELECT and MULTI_SELECT columns must define at least one option"
                )
            elif target_type not in (SqlType.SELECT, SqlType.MULTI_SELECT):
                set_fields["options"] = None

        old_type = column.type
        old_name = self._sanitize_identifier(column.name)
        new_name = self._sanitize_identifier(
            set_fields["name"] if "name" in set_fields else column.name
        )
        new_type = set_fields.get("type", column.type)

        # Handle physical column changes if name or type is being updated
        if "name" in set_fields or "type" in set_fields:
            if not is_valid_sql_type(new_type):
                raise ValueError(f"Invalid type: {new_type}")

            # Build ALTER COLUMN statement using safe DDL construction
            if "name" in set_fields and set_fields["name"] != column.name:
                await conn.execute(
                    sa.DDL(
                        "ALTER TABLE %s RENAME COLUMN %s TO %s",
                        (
                            full_table_name,
                            quote_identifier(old_name),
                            quote_identifier(new_name),
                        ),
                    )
                )
            if "type" in set_fields:
                # Map SELECT -> TEXT, MULTI_SELECT -> JSONB for physical storage
                if target_type is SqlType.SELECT:
                    physical_type = SqlType.TEXT.value
                elif target_type is SqlType.MULTI_SELECT:
                    physical_type = SqlType.JSONB.value
                else:
                    physical_type = (
                        "BIGINT" if SqlType(new_type) == SqlType.INTEGER else new_type
                    )
                await conn.execute(
                    sa.DDL(
                        "ALTER TABLE %s ALTER COLUMN %s TYPE %s",
                        (full_table_name, quote_identifier(new_name), physical_type),
                    )
                )
        if "nullable" in set_fields:
            constraint = "DROP NOT NULL" if set_fields["nullable"] else "SET NOT NULL"
            await conn.execute(
                sa.DDL(
                    # SAFE f-string: constraint is a controlled literal string ("DROP NOT NULL" or "SET NOT NULL")
                    # No user input is interpolated here - only predefined SQL keywords
                    f"ALTER TABLE %s ALTER COLUMN %s {constraint}",
                    (full_table_name, quote_identifier(new_name)),
                )
            )
        if "default" in set_fields:
            updated_default = set_fields["default"]
            if updated_default is None:
                await conn.execute(
                    sa.DDL(
                        "ALTER TABLE %s ALTER COLUMN %s DROP DEFAULT",
                        (full_table_name, quote_identifier(new_name)),
                    )
                )
            else:
                normalized_default, formatted_default = prepare_default_value(
                    SqlType(new_type if "type" in set_fields else column.type),
                    updated_default,
                )
                set_fields["default"] = normalized_default
                await conn.execute(
                    sa.DDL(
                        "ALTER TABLE %s ALTER COLUMN %s SET DEFAULT %s",
                        (
                            full_table_name,
                            quote_identifier(new_name),
                            formatted_default,
                        ),
                    )
                )

        # Update the column metadata
        if "name" in set_fields:
            set_fields["name"] = new_name
        for key, value in set_fields.items():
            setattr(column, key, value)

        if old_name != column.name or old_type != column.type:
            await self.search.column_changed(collection, column)
        change = changed(before, _column_settings(column), column=column)
        if change is not None:
            # The ORM compares JSON with ==, which takes 1 and true as equal,
            # so save the JSON settings JSON says changed.
            for key in ("default", "options"):
                if key in change.new:
                    flag_modified(column, key)
            await self.schema_events.record(
                column.table_id, TableSchemaEventType.COLUMN_UPDATED, change
            )
        await self.session.flush()
        return column

    async def create_unique_index(self, table: Table, column_name: str) -> None:
        """Create a unique index on a column and record the change.

        Search doesn't read unique indexes, and CREATE INDEX already makes this
        table's writers wait.

        Note:
            Takes no workspace search lock. A transaction that later takes that
            lock exclusively must call ``search.lock_scope()`` first; see
            ``tracecat.search.service``.
        """
        await self._ensure_schema_unmanaged(table.id)
        # Check if another index already exists
        index = await self.get_index(table)
        if len(index) > 0:
            raise ValueError("Table cannot have multiple unique indexes")

        full_table_name = self._full_table_name(table.name)

        # Sanitize column names to prevent SQL injection
        resolved_column_name = self._resolve_external_column_name(table, column_name)
        sanitized_column = self._sanitize_identifier(resolved_column_name)

        # Create a descriptive name for the index
        # Format: uq_[table_name]_[col1]_[col2]_etc
        index_name = f"uq_{table.name}_{sanitized_column}"

        # Get database connection
        conn = await self.session.connection()

        # Execute the CREATE UNIQUE INDEX SQL command. A unique index can only be
        # built when the column has no duplicate values, so an IntegrityError here
        # means the existing data conflicts. Surface it as a typed error (mapped
        # to a 409) instead of leaking a raw database error as a 500.
        try:
            await conn.execute(
                sa.DDL(
                    "CREATE UNIQUE INDEX %s ON %s (%s)",
                    (
                        index_name,  # Name of the index
                        full_table_name,  # Table to create index on
                        quote_identifier(sanitized_column),  # Column to index
                    ),
                )
            )
            await self.session.flush()
        except IntegrityError as e:
            raise ColumnHasDuplicateValuesError(
                f"Column '{resolved_column_name}' contains duplicate values. "
                "Remove duplicates before creating a unique index."
            ) from e
        await self._record_index_change(table, resolved_column_name, is_index=True)

    async def drop_unique_index(self, table: Table, column_name: str) -> None:
        """Drop the unique index on a column and record the change.

        Search doesn't read unique indexes, and DROP INDEX already makes this
        table's writers wait.

        Note:
            Takes no workspace search lock. A transaction that later takes that
            lock exclusively must call ``search.lock_scope()`` first; see
            ``tracecat.search.service``.
        """
        await self._ensure_schema_unmanaged(table.id)
        schema_name = self._get_schema_name()

        resolved_column_name = self._resolve_external_column_name(table, column_name)
        sanitized_column = self._sanitize_identifier(resolved_column_name)

        indexes = await self._get_unique_indexes(table)
        index_name = next(
            (
                name
                for name, column, immediate in indexes
                if immediate and column == sanitized_column
            ),
            None,
        )
        if index_name is None:
            raise ValueError(f"No unique index exists on column '{column_name}'")

        qualified_index = (
            f"{quote_identifier(schema_name)}.{quote_identifier(index_name)}"
        )

        conn = await self.session.connection()
        await conn.execute(sa.DDL("DROP INDEX %s", (qualified_index,)))

        await self.session.flush()
        await self._record_index_change(table, resolved_column_name, is_index=False)

    async def _record_index_change(
        self, table: Table, column_name: str, *, is_index: bool
    ) -> None:
        """Record a column's unique index being created or dropped.

        The create or drop just succeeded, so the column had the opposite.
        """
        column = next(column for column in table.columns if column.name == column_name)
        change = changed(
            {"is_index": not is_index}, {"is_index": is_index}, column=column
        )
        if change is not None:
            await self.schema_events.record(
                table.id, TableSchemaEventType.COLUMN_UPDATED, change
            )

    @_column_ddl_errors
    @audit_log(resource_type="table_column", action="delete")
    async def delete_column(self, column: TableColumn) -> None:
        """Remove a column from an existing table."""
        await self._ensure_schema_unmanaged(column.table_id)
        collection = await self.search.for_table(column.table_id)
        table = await self.search.table(column.table_id)
        column = self._live_column(table, column.id)
        await self.search.column_changed(collection, column, removed=True)
        self._assert_user_column_name_allowed(column.name)
        full_table_name = self._full_table_name(table.name)
        sanitized_column = self._sanitize_identifier(column.name)
        index_columns = await self.get_index(table)
        await self.schema_events.record(
            table.id,
            TableSchemaEventType.COLUMN_DELETED,
            ColumnSnapshot(
                column=_column_definition(column, is_index=column.name in index_columns)
            ),
        )

        # Delete the column metadata first
        await self.session.delete(column)

        # Drop the column from the physical table using DDL
        conn = await self.session.connection()
        await conn.execute(
            sa.DDL(
                "ALTER TABLE %s DROP COLUMN %s",
                (full_table_name, quote_identifier(sanitized_column)),
            )
        )

        await self.session.flush()

    """Rows"""

    async def get_row(self, table: Table, row_id: UUID) -> Any:
        """Get a row by ID."""
        schema_name = self._get_schema_name()
        sanitized_table_name = self._sanitize_identifier(table.name)
        conn = await self.session.connection()
        stmt = (
            sa.select(*self._visible_columns(table))
            .select_from(sa.table(sanitized_table_name, schema=schema_name))
            .where(sa.column("id") == row_id)
        )
        result = await conn.execute(stmt)
        row = result.mappings().first()
        if row is None:
            raise TracecatNotFoundError(f"Row {row_id} not found in table {table.name}")
        return dict(row)

    async def get_rows(
        self, table: Table, row_ids: Sequence[UUID]
    ) -> dict[UUID, dict[str, Any]]:
        """Get rows by ID, keyed by row ID."""
        if not row_ids:
            return {}

        schema_name = self._get_schema_name()
        sanitized_table_name = self._sanitize_identifier(table.name)
        table_clause = sa.table(sanitized_table_name, schema=schema_name)
        conn = await self.session.connection()
        rows_by_id: dict[UUID, dict[str, Any]] = {}
        unique_row_ids = list(dict.fromkeys(row_ids))

        for start in range(0, len(unique_row_ids), _TABLE_ROW_READ_BATCH_SIZE):
            batch = unique_row_ids[start : start + _TABLE_ROW_READ_BATCH_SIZE]
            stmt = (
                sa.select(*self._visible_columns(table))
                .select_from(table_clause)
                .where(sa.column("id").in_(batch))
            )
            result = await conn.execute(stmt)
            for row in result.mappings():
                row_data: dict[str, Any] = dict(row)
                row_id = row_data.get("id")
                if not isinstance(row_id, UUID):
                    raise TypeError("Table row ID must be a UUID")
                rows_by_id[row_id] = row_data

        return rows_by_id

    async def insert_row(
        self,
        table: Table,
        params: TableRowInsert,
    ) -> dict[str, Any]:
        """Insert a new row into the table.

        Args:
            table: The table to insert into
            params: The row data to insert

        Returns:
            A mapping containing the inserted row data

        Raises:
            ValueError: If conflict keys are specified but not present in the data
            DBAPIError: If there's no unique index on the specified conflict keys
        """
        collection = await self.search.for_table(table.id, row_write=True)
        upsert = params.upsert
        operations = (
            (TableTriggerOperation.INSERT, TableTriggerOperation.UPDATE)
            if upsert
            else (TableTriggerOperation.INSERT,)
        )
        table, plan = await self._table_for_write(table.id, *operations)
        schema_name = self._get_schema_name()
        conn = await self.session.connection()

        row_data = self._normalize_row_inputs(table, params.data, inserting=True)
        audit = await self._row_audit(table)
        col_map = {c.name: c for c in table.columns}
        visible = visible_column_names([column.name for column in table.columns])
        needs_indexing = True

        value_clauses: dict[str, sa.BindParameter] = {}
        cols = []

        sanitized_table_name = self._sanitize_identifier(table.name)

        for col, value in row_data.items():
            value_clauses[col] = to_sql_clause(
                value, col_map[col].name, SqlType(col_map[col].type)
            )
            cols.append(sa.column(self._sanitize_identifier(col)))

        stmt: sa.Insert | sa.Select[Any]
        if not upsert:
            stmt = (
                sa.insert(sa.table(sanitized_table_name, *cols, schema=schema_name))
                .values(**value_clauses)
                .returning(*self._visible_columns(table))
            )
            stmt = wrap_row_write(stmt, output=visible, plan=plan, audit=audit)
        else:
            # For upsert operations
            table_obj = sa.table(
                sanitized_table_name,
                *cols,
                sa.column(_UPDATED_AT_COLUMN),
                schema=schema_name,
            )
            pg_stmt = insert(table_obj)
            pg_stmt = pg_stmt.values(**value_clauses)

            # Get columns with unique constraints for conflict resolution
            index = await self._get_upsert_index(table)

            # Ensure all conflict keys are actually in the data
            if not all(key in value_clauses for key in index):
                raise ValueError("Data to upsert must contain the unique index column")

            # Define what gets updated on conflict
            update_dict: dict[str, sa.ColumnElement[Any]] = {
                col: pg_stmt.excluded[col]
                for col in value_clauses.keys()
                if col not in index  # Don't update the unique columns
            }

            target = sa.and_(*[sa.column(key) == value_clauses[key] for key in index])
            existing = select(sa.column("id")).select_from(table_obj).where(target)
            # With triggers or history, this read also locks the row, so the
            # write's own read of the old row sees the values it replaces.
            if plan is not None or audit is not None:
                existing = existing.with_for_update()
            existed = await self.session.scalar(existing)
            needs_indexing = existed is None or bool(
                self.search.selected_names(collection, table).intersection(update_dict)
            )
            compared = list(update_dict)
            if update_dict:
                update_dict[_UPDATED_AT_COLUMN] = _updated_at_now()
            stmt = pg_stmt.on_conflict_do_update(
                index_elements=index, set_=update_dict
            ).returning(*self._visible_columns(table))
            old_rows = (
                select(*self._visible_columns(table))
                .select_from(table_obj)
                .where(target)
            )
            stmt = wrap_row_write(
                stmt,
                output=visible,
                plan=plan,
                audit=audit,
                old_rows=old_rows,
                compared=compared,
                upsert=True,
            )

        result = await _execute_row_write(
            conn.execute(stmt), [column.name for column in table.columns]
        )
        await self.session.flush()
        row = result.mappings().one()
        if needs_indexing:
            await self.search.record_rows(collection, [row["id"]])
        return dict(row)

    async def update_row(
        self,
        table: Table,
        row_id: UUID,
        data: dict[str, Any],
    ) -> dict[str, Any]:
        """Update an existing row in the table.

        Args:
            table: The table containing the row to update
            row_id: The ID of the row to update
            data: Dictionary of column names and values to update

        Returns:
            The updated row data

        Raises:
            TracecatNotFoundError: If the row does not exist
            TableRowError: If no columns are provided
        """
        if not data:
            raise TableRowError(
                "empty_update", "Row update must include at least one column."
            )
        collection = await self.search.for_table(table.id, row_write=True)
        table, plan = await self._table_for_write(
            table.id, TableTriggerOperation.UPDATE
        )
        schema_name = self._get_schema_name()
        conn = await self.session.connection()

        # Normalise inputs and build update statement using SQLAlchemy
        normalised_data = self._normalize_row_inputs(table, data)
        col_map = {c.name: c for c in table.columns}
        sanitized_table_name = self._sanitize_identifier(table.name)
        value_clauses: dict[str, sa.BindParameter] = {}
        cols = []
        for column_name, value in normalised_data.items():
            cols.append(sa.column(self._sanitize_identifier(column_name)))
            value_clauses[column_name] = to_sql_clause(
                value, col_map[column_name].name, SqlType(col_map[column_name].type)
            )

        table_obj = sa.table(
            sanitized_table_name,
            *cols,
            sa.column(_UPDATED_AT_COLUMN),
            schema=schema_name,
        )
        target = sa.column("id") == row_id
        stmt: sa.Update | sa.Select[Any] = (
            sa.update(table_obj)
            .where(target)
            .values(**value_clauses, **{_UPDATED_AT_COLUMN: _updated_at_now()})
            .returning(*self._visible_columns(table))
        )
        stmt = await self._with_old_rows(
            stmt,
            table,
            table_obj,
            target,
            plan=plan,
            audit=await self._row_audit(table),
            compared=list(normalised_data),
        )

        result = await _execute_row_write(
            conn.execute(stmt), [column.name for column in table.columns]
        )
        await self.session.flush()

        try:
            row = result.mappings().one()
        except NoResultFound:
            raise TracecatNotFoundError(
                f"Row {row_id} not found in table {table.name}"
            ) from None

        if self.search.selected_names(collection, table).intersection(normalised_data):
            await self.search.record_rows(collection, [row_id])
        return dict(row)

    async def delete_row(self, table: Table, row_id: UUID) -> None:
        """Delete a row from the table."""
        collection = await self.search.for_table(table.id, row_write=True)
        table = await self.search.table(table.id)
        schema_name = self._get_schema_name()
        sanitized_table_name = self._sanitize_identifier(table.name)
        conn = await self.session.connection()
        table_clause = sa.table(sanitized_table_name, schema=schema_name)
        write = await self._delete_rows(table, table_clause, sa.column("id") == row_id)
        deleted_ids = (await conn.execute(write)).scalars().all()
        await self.search.record_rows(collection, deleted_ids, deleted=True)
        await self.session.flush()

    async def _delete_rows(
        self,
        table: Table,
        table_clause: sa.TableClause,
        target: sa.ColumnElement[bool],
    ) -> sa.Select[Any]:
        """The delete returning row IDs, recording each deleted row if audited.

        A person's delete first locks the rows, so the statement's snapshot
        holds every line a concurrent writer committed for them and each
        line supersedes the latest one. Automated deletes skip the lock.
        """
        audit = await self._row_audit(table)
        if audit is not None and audit.human:
            await lock_rows(self.session, table_clause, target)
        return wrap_row_write(
            sa.delete(table_clause)
            .where(target)
            .returning(*self._visible_columns(table)),
            output=["id"],
            plan=None,
            audit=audit,
        )

    async def batch_delete_rows(self, table: Table, row_ids: list[UUID]) -> int:
        """Delete multiple rows from the table.

        Args:
            table: The table containing the rows to delete
            row_ids: List of row IDs to delete

        Returns:
            Number of rows deleted
        """
        collection = await self.search.for_table(table.id, row_write=True)
        table = await self.search.table(table.id)
        await self._lock_batch_writes(table)
        schema_name = self._get_schema_name()
        sanitized_table_name = self._sanitize_identifier(table.name)
        conn = await self.session.connection()
        table_clause = sa.table(sanitized_table_name, schema=schema_name)
        write = await self._delete_rows(
            table, table_clause, sa.column("id").in_(row_ids)
        )
        deleted_ids = (await conn.execute(write)).scalars().all()
        await self.search.record_rows(collection, deleted_ids, deleted=True)
        await self.session.flush()
        return len(deleted_ids)

    async def batch_update_rows(
        self, table: Table, row_ids: list[UUID], data: dict[str, Any]
    ) -> int:
        """Update multiple rows in the table with the same data.

        Args:
            table: The table containing the rows to update
            row_ids: List of row IDs to update
            data: Dictionary of column names and values to set

        Returns:
            Number of rows updated
        """
        collection = await self.search.for_table(table.id, row_write=True)
        table, plan = await self._table_for_write(
            table.id, TableTriggerOperation.UPDATE
        )
        await self._lock_batch_writes(table)
        schema_name = self._get_schema_name()
        conn = await self.session.connection()

        normalised_data = self._normalize_row_inputs(table, data)
        col_map = {c.name: c for c in table.columns}
        sanitized_table_name = self._sanitize_identifier(table.name)
        value_clauses: dict[str, sa.BindParameter] = {}
        cols = []
        for column_name, value in normalised_data.items():
            cols.append(sa.column(self._sanitize_identifier(column_name)))
            value_clauses[column_name] = to_sql_clause(
                value, col_map[column_name].name, SqlType(col_map[column_name].type)
            )

        table_obj = sa.table(
            sanitized_table_name,
            *cols,
            sa.column(_UPDATED_AT_COLUMN),
            schema=schema_name,
        )
        target = sa.column("id").in_(row_ids)
        stmt = (
            sa.update(table_obj)
            .where(target)
            .values(**value_clauses, **{_UPDATED_AT_COLUMN: _updated_at_now()})
        )
        write = await self._with_old_rows(
            stmt.returning(*self._visible_columns(table)),
            table,
            table_obj,
            target,
            plan=plan,
            audit=await self._row_audit(table),
            compared=list(normalised_data),
            output=["id"],
        )

        changed_ids = (await conn.execute(write)).scalars().all()
        if self.search.selected_names(collection, table).intersection(normalised_data):
            await self.search.record_rows(collection, changed_ids)
        await self.session.flush()
        return len(changed_ids)

    async def aggregate_rows(
        self,
        table_name: str,
        request: TableAggregateRequest,
    ) -> AggregateResponse:
        """Filter and aggregate rows in a workspace-scoped table."""
        table = await self.get_table_by_name(table_name)
        schema_name = self._get_schema_name()
        sanitized_table_name = self._sanitize_identifier(table.name)
        physical_table = sa.table(sanitized_table_name, schema=schema_name)
        resolver = TableFieldResolver(table.columns)

        statement = sa.select(sa.literal(1)).select_from(physical_table)
        if request.filters is not None:
            statement = statement.where(compile_filter(request.filters, resolver))

        requested_fields = {group.field for group in request.group_by}
        requested_fields.update(
            agg.field for agg in request.aggs if agg.field is not None
        )
        resolved_fields = {
            field: resolved
            for field in requested_fields
            if (resolved := resolver.resolve_aggregation(field)) is not None
        }
        statement = compile_aggregation(
            statement,
            request,
            resolved_fields,
            limit=request.limit,
            base_has_multi_valued_join=False,
        )

        txn_cm = (
            self.session.begin_nested()
            if self.session.in_transaction()
            else self.session.begin()
        )
        async with txn_cm as txn:
            conn = await txn.session.connection()
            try:
                async with query_execution_context(txn.session):
                    result = await conn.execute(
                        statement,
                        execution_options={"isolation_level": "READ COMMITTED"},
                    )
                rows = [dict(row) for row in result.mappings().all()]
            except _RETRYABLE_DB_EXCEPTIONS as exc:
                self.logger.warning(
                    "Retryable DB exception occurred during table aggregation",
                    kind=type(exc).__name__,
                    error=str(exc),
                    table=table_name,
                    schema=schema_name,
                )
                raise
            except ProgrammingError as exc:
                root: BaseException = exc
                while root.__cause__ is not None:
                    root = root.__cause__
                if isinstance(root, UndefinedTableError):
                    raise TracecatNotFoundError(
                        f"Table '{table_name}' does not exist"
                    ) from exc
                raise

        truncated = len(rows) > request.limit
        return AggregateResponse(
            groups=rows[: request.limit],
            truncated=truncated,
        )

    @retry(
        retry=retry_if_exception_type(_RETRYABLE_DB_EXCEPTIONS),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=0.1, min=0.2, max=2),
        reraise=True,
    )
    async def lookup_rows(
        self,
        table_name: str,
        *,
        columns: Sequence[str],
        values: Sequence[Any],
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Lookup a value in a table with automatic retry on database errors."""
        if len(values) != len(columns):
            raise ValueError("Values and column names must have the same length")

        schema_name = self._get_schema_name()
        table = await self.get_table_by_name(table_name)
        sanitized_table_name = self._sanitize_identifier(table.name)

        conditions = self._lookup_conditions(table, columns, values)
        stmt = (
            sa.select(*self._visible_columns(table))
            .select_from(sa.table(sanitized_table_name, schema=schema_name))
            .where(sa.and_(*conditions))
        )
        if limit is not None:
            stmt = stmt.limit(limit)
        txn_cm = (
            self.session.begin_nested()
            if self.session.in_transaction()
            else self.session.begin()
        )
        async with txn_cm as txn:
            conn = await txn.session.connection()
            try:
                result = await conn.execute(
                    stmt,
                    execution_options={
                        "isolation_level": "READ COMMITTED",
                    },
                )
                return [dict(row) for row in result.mappings().all()]
            except _RETRYABLE_DB_EXCEPTIONS as e:
                # Log the error for debugging
                # Note: Context manager handles rollback (savepoint or full) automatically
                self.logger.warning(
                    "Retryable DB exception occurred",
                    kind=type(e).__name__,
                    error=str(e),
                    table=table_name,
                    schema=schema_name,
                )
                raise
            except ProgrammingError as e:
                while (cause := e.__cause__) is not None:
                    e = cause
                if isinstance(e, UndefinedTableError):
                    raise TracecatNotFoundError(
                        f"Table '{table_name}' does not exist"
                    ) from e
                raise
            except Exception as e:
                self.logger.error(
                    "Unexpected DB exception occurred",
                    kind=type(e).__name__,
                    error=str(e),
                    table=table_name,
                    schema=schema_name,
                )
                raise

    async def lookup_rows_page(
        self,
        table_name: str,
        *,
        columns: Sequence[str],
        values: Sequence[Any],
        limit: int | None = None,
        cursor: str | None = None,
    ) -> CursorPaginatedResponse[dict[str, Any]]:
        """Lookup matching rows with cursor-based pagination."""
        if len(values) != len(columns):
            raise ValueError("Values and column names must have the same length")

        page_limit = (
            limit if limit is not None else config.TRACECAT__LIMIT_TABLE_SEARCH_DEFAULT
        )
        schema_name = self._get_schema_name()
        table = await self.get_table_by_name(table_name)
        sanitized_table_name = self._sanitize_identifier(table.name)

        visible_columns = self._visible_columns(table)
        conditions = self._lookup_conditions(table, columns, values)
        stmt = (
            sa.select(*visible_columns)
            .select_from(sa.table(sanitized_table_name, schema=schema_name))
            .where(sa.and_(*conditions))
        )
        ordering = (
            sa.column("created_at", sa.TIMESTAMP(timezone=True)).desc(),
            sa.column("id", sa.Uuid()).desc(),
        )
        visible_names = tuple(column.name for column in visible_columns)

        def build_row(row_values: tuple[object, ...]) -> dict[str, Any]:
            return dict(zip(visible_names, row_values, strict=True))

        try:
            page = await paginate(
                self.session,
                stmt,
                page=PageParams(limit=page_limit, cursor=cursor),
                order_by=ordering,
                row_factory=build_row,
            )
        except PaginationError:
            raise
        except ProgrammingError as e:
            while (cause := e.__cause__) is not None:
                e = cause
            if isinstance(e, UndefinedTableError):
                raise TracecatNotFoundError(
                    f"Table '{table_name}' does not exist"
                ) from e
            raise
        except Exception as e:
            self.logger.error(
                "Unexpected DB exception occurred during paginated lookup",
                kind=type(e).__name__,
                error=str(e),
                table=table_name,
                schema=schema_name,
            )
            raise

        return CursorPaginatedResponse(
            items=page.items,
            next_cursor=page.next_cursor,
            prev_cursor=page.prev_cursor,
            has_more=page.has_more,
            has_previous=page.has_previous,
        )

    @retry(
        retry=retry_if_exception_type(_RETRYABLE_DB_EXCEPTIONS),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=0.1, min=0.2, max=2),
        reraise=True,
    )
    async def exists_rows(
        self,
        table_name: str,
        *,
        columns: Sequence[str],
        values: Sequence[Any],
    ) -> bool:
        """Efficient existence check for rows matching column/value pairs.

        Uses a SQL EXISTS query so the database can short-circuit at the first match.
        """
        if len(values) != len(columns):
            raise ValueError("Values and column names must have the same length")

        schema_name = self._get_schema_name()
        table = await self.get_table_by_name(table_name)
        sanitized_table_name = self._sanitize_identifier(table.name)

        table_clause = sa.table(sanitized_table_name, schema=schema_name)
        condition = sa.and_(*self._lookup_conditions(table, columns, values))

        exists_stmt = sa.exists(sa.select(1).select_from(table_clause).where(condition))
        stmt = sa.select(exists_stmt)

        txn_cm = (
            self.session.begin_nested()
            if self.session.in_transaction()
            else self.session.begin()
        )
        async with txn_cm as txn:
            conn = await txn.session.connection()
            try:
                result = await conn.execute(
                    stmt,
                    execution_options={
                        "isolation_level": "READ COMMITTED",
                    },
                )
                exists_val = result.scalar()
                return bool(exists_val)
            except _RETRYABLE_DB_EXCEPTIONS as e:
                # Note: Context manager handles rollback (savepoint or full) automatically
                self.logger.warning(
                    "Retryable DB exception occurred during exists_rows",
                    kind=type(e).__name__,
                    error=str(e),
                    table=table_name,
                    schema=schema_name,
                )
                raise
            except ProgrammingError as e:
                while (cause := e.__cause__) is not None:
                    e = cause
                if isinstance(e, UndefinedTableError):
                    raise TracecatNotFoundError(
                        f"Table '{table_name}' does not exist"
                    ) from e
                raise
            except Exception as e:
                self.logger.error(
                    "Unexpected DB exception occurred during exists_rows",
                    kind=type(e).__name__,
                    error=str(e),
                    table=table_name,
                    schema=schema_name,
                )
                raise

    async def search_rows(
        self,
        table: Table,
        *,
        search_term: str | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        updated_before: datetime | None = None,
        updated_after: datetime | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        reverse: bool = False,
        order_by: str | None = None,
        sort: Literal["asc", "desc"] | None = None,
        search_column: str | None = None,
    ) -> CursorPaginatedResponse[dict[str, Any]]:
        """Search rows in a table using cursor-based pagination."""
        page_limit = (
            limit if limit is not None else config.TRACECAT__LIMIT_TABLE_SEARCH_DEFAULT
        )
        params = CursorPaginationParams(
            limit=page_limit,
            cursor=cursor,
            reverse=reverse,
        )
        return await self.list_rows(
            table=table,
            params=params,
            search_term=search_term,
            start_time=start_time,
            end_time=end_time,
            updated_before=updated_before,
            updated_after=updated_after,
            order_by=order_by,
            sort=sort,
            search_column=search_column,
        )

    async def list_rows(
        self,
        table: Table,
        params: CursorPaginationParams,
        search_term: str | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        updated_before: datetime | None = None,
        updated_after: datetime | None = None,
        order_by: str | None = None,
        sort: Literal["asc", "desc"] | None = None,
        search_column: str | None = None,
        row_ids: sa.Select[tuple[UUID]] | None = None,
    ) -> CursorPaginatedResponse[dict[str, Any]]:
        """List rows in a table with cursor-based pagination.

        Args:
            table: The table to search in
            params: Cursor pagination parameters
            search_term: Text to search for across all text and JSONB columns
            start_time: Filter records created after this time
            end_time: Filter records created before this time
            updated_before: Filter records updated before this time
            updated_after: Filter records updated after this time
            order_by: Column name to order by (defaults to created_at)
            sort: Sort direction, "asc" or "desc" (defaults to desc)
            search_column: Restrict search_term to this one column. It must be
                a text-searchable column. Ignored without a search_term.
            row_ids: Restrict results to rows whose ID is selected by this query

        Returns:
            Cursor paginated response with matching rows

        Raises:
            TracecatNotFoundError: If the table does not exist
            ValueError: If search parameters are invalid, or the order_by or
                search_column column doesn't exist
        """
        schema_name = self._get_schema_name()
        sanitized_table_name = self._sanitize_identifier(table.name)

        # Build the base query
        visible_columns = self._visible_columns(table)
        stmt = sa.select(*visible_columns).select_from(
            sa.table(sanitized_table_name, schema=schema_name)
        )

        # Build WHERE conditions
        where_conditions = []

        # Add text search conditions
        if search_term:
            # Validate search term to prevent abuse
            if len(search_term) > 1000:
                raise ValueError("Search term cannot exceed 1000 characters")
            if "\x00" in search_term:
                raise ValueError("Search term cannot contain null bytes")

            # Get all text-searchable columns (TEXT and JSONB types)
            searchable_columns = [
                col.name
                for col in table.columns
                if col.type
                in (
                    SqlType.TEXT.value,
                    SqlType.JSONB.value,
                    SqlType.SELECT.value,
                    SqlType.MULTI_SELECT.value,
                )
            ]

            if search_column is not None:
                try:
                    search_column = self._resolve_external_column_name(
                        table, search_column
                    )
                except ValueError as e:
                    raise ValueError(f"Invalid search_column: {search_column}") from e
                if search_column not in searchable_columns:
                    raise ValueError(
                        f"Column {search_column} does not support text search"
                    )
                searchable_columns = [search_column]

            if searchable_columns:
                # Use SQLAlchemy's concat function for proper parameter binding
                search_pattern = sa.func.concat("%", search_term, "%")
                search_conditions = []
                for col_name in searchable_columns:
                    sanitized_col = self._sanitize_identifier(col_name)
                    if col_name in [
                        c.name
                        for c in table.columns
                        if c.type in (SqlType.JSONB.value, SqlType.MULTI_SELECT.value)
                    ]:
                        # For JSONB columns, convert to text for searching
                        search_conditions.append(
                            sa.func.cast(sa.column(sanitized_col), sa.TEXT).ilike(
                                search_pattern
                            )
                        )
                    else:
                        # For TEXT columns, search directly
                        search_conditions.append(
                            sa.column(sanitized_col).ilike(search_pattern)
                        )
                where_conditions.append(sa.or_(*search_conditions))
            else:
                # No searchable columns found, search_term will have no effect
                self.logger.warning(
                    "No searchable columns found for text search",
                    table=table.name,
                    search_term=search_term,
                )

        if row_ids is not None:
            where_conditions.append(sa.column("id", sa.Uuid()).in_(row_ids))

        # Add date filters
        if start_time is not None:
            where_conditions.append(sa.column("created_at") >= start_time)

        if end_time is not None:
            where_conditions.append(sa.column("created_at") <= end_time)

        if updated_after is not None:
            where_conditions.append(sa.column("updated_at") >= updated_after)

        if updated_before is not None:
            where_conditions.append(sa.column("updated_at") <= updated_before)

        # Apply WHERE conditions if any
        if where_conditions:
            stmt = stmt.where(sa.and_(*where_conditions))

        # Determine sort column and direction
        sort_column = order_by or "created_at"
        sort_direction = sort or "desc"

        # Resolve the sort column like search_column: exact, then normalized.
        # System columns are always available.
        try:
            sort_column = self._resolve_external_column_name(table, sort_column)
        except ValueError as e:
            raise ValueError(f"Invalid order_by column: {sort_column}") from e

        if sort_column == "id":
            sort_type: sa.types.TypeEngine[Any] = sa.Uuid()
        elif sort_column in {"created_at", "updated_at"}:
            sort_type = sa.TIMESTAMP(timezone=True)
        else:
            table_column = next(
                column for column in table.columns if column.name == sort_column
            )
            sort_type = self._sa_type_for_column(SqlType(table_column.type))

        sort_col = sa.column(self._sanitize_identifier(sort_column), sort_type)
        id_col = sa.column("id", sa.Uuid())

        # ``reverse`` remains accepted at the service boundary for compatibility;
        # the opaque cursor now owns scan direction.
        if sort_column == "id":
            if sort_direction == "asc":
                ordering = (sort_col.asc(),)
            else:
                ordering = (sort_col.desc(),)
        else:
            if sort_direction == "asc":
                ordering = (sort_col.asc(), id_col.asc())
            else:
                ordering = (sort_col.desc(), id_col.desc())

        visible_names = tuple(column.name for column in visible_columns)

        def build_row(values: tuple[object, ...]) -> dict[str, Any]:
            return dict(zip(visible_names, values, strict=True))

        try:
            page = await paginate(
                self.session,
                stmt,
                page=PageParams(limit=params.limit, cursor=params.cursor),
                order_by=ordering,
                row_factory=build_row,
            )
        except PaginationError:
            raise
        except ProgrammingError as e:
            while (cause := e.__cause__) is not None:
                e = cause
            if isinstance(e, UndefinedTableError):
                raise TracecatNotFoundError(
                    f"Table '{table.name}' does not exist"
                ) from e
            raise
        except Exception as e:
            self.logger.error(
                "Unexpected DB exception occurred during paginated search",
                kind=type(e).__name__,
                error=str(e),
                table=table.name,
                schema=schema_name,
            )
            raise

        return CursorPaginatedResponse(
            items=page.items,
            next_cursor=page.next_cursor,
            prev_cursor=page.prev_cursor,
            has_more=page.has_more,
            has_previous=page.has_previous,
        )

    async def iter_rows_csv(
        self, table: Table, *, include_header: bool = True
    ) -> AsyncIterator[str]:
        """Stream every row of a table as CSV text chunks, oldest first.

        System columns (``id``, ``created_at``, ``updated_at``) are omitted so the
        output can be imported back with ``import_table_from_csv``.
        """
        exporter = CSVExporter(table.columns)
        if include_header and exporter.columns:
            yield exporter.header()

        cursor: str | None = None
        while True:
            page = await self.list_rows(
                table,
                CursorPaginationParams(
                    limit=config.TRACECAT__LIMIT_CURSOR_MAX, cursor=cursor
                ),
                order_by="created_at",
                sort="asc",
            )
            if page.items and exporter.columns:
                yield exporter.rows(page.items)
            if not page.has_more or page.next_cursor is None:
                break
            cursor = page.next_cursor

    def _batch_write_statement(
        self,
        table: Table,
        table_obj: sa.TableClause,
        col_set: frozenset[str],
        rows: list[dict[str, Any]],
        index: list[str] | None,
        plan: TableTriggerPlan | None,
        audit: RowAudit | None,
    ) -> tuple[sa.Select[Any], sa.ColumnElement[bool] | None]:
        """A batch insert, or with ``index`` an upsert, that records its changes.

        Returns:
            The statement, which returns the written row IDs, and for an
            upsert the rows it may change, which the caller locks first.
        """
        returning = self._visible_columns(table)
        if index is None:
            write = sa.insert(table_obj).values(rows).returning(*returning)
            return wrap_row_write(write, output=["id"], plan=plan, audit=audit), None

        pg_stmt = insert(table_obj).values(rows)

        # Columns to update on conflict: all non-index columns present in this group.
        #
        # We wrap the new value in COALESCE(new, existing) so that if the incoming
        # value is NULL we keep the existing value. This matches the behaviour
        # promised in the function docstring.
        update_dict: dict[sa.ColumnClause[Any], sa.ColumnElement[Any]] = {}
        for raw_col_name in col_set:
            sanitized_name = self._sanitize_identifier(raw_col_name)
            if sanitized_name in index:
                # Never update columns that are part of the unique index
                continue

            column_obj = table_obj.c[sanitized_name]
            update_dict[column_obj] = sa.func.coalesce(
                pg_stmt.excluded[sanitized_name],
                column_obj,
            )

        compared = [column.key for column in update_dict]
        target = sa.tuple_(*(table_obj.c[key] for key in index)).in_(
            [tuple(row[key] for key in index) for row in rows]
        )
        if update_dict:
            update_dict[table_obj.c[_UPDATED_AT_COLUMN]] = _updated_at_now()
            stmt = pg_stmt.on_conflict_do_update(
                index_elements=index,
                set_=update_dict,
            )
        else:
            # Nothing to update (e.g., the only columns present are the unique index)
            stmt = pg_stmt.on_conflict_do_nothing(index_elements=index)
        write = self._wrap_with_old_rows(
            stmt.returning(*returning),
            table,
            table_obj,
            target,
            plan=plan,
            audit=audit,
            compared=compared,
            output=["id"],
            upsert=True,
        )
        return write, target

    async def batch_insert_rows(
        self,
        table: Table,
        rows: list[dict[str, Any]],
        *,
        upsert: bool = False,
        chunk_size: int = 1000,
    ) -> int:
        """Insert multiple rows into the table atomically.

        Args:
            table: The table to insert into
            rows: List of row data to insert
            upsert: If True, update existing rows on conflict based on unique index.
                   Uses COALESCE to preserve existing column values when the new
                   value is NULL (i.e., when a row doesn't include that column)
            chunk_size: Maximum number of rows to insert in a single transaction

        Returns:
            Number of rows affected (inserted + updated)

        Raises:
            ValueError: If the batch size exceeds the chunk_size, table lacks
                       unique index for upsert, or rows lack index columns
            DBAPIError: If there's a database error during insertion
        """
        if not rows:
            return 0

        if len(rows) > chunk_size:
            raise ValueError(f"Batch size {len(rows)} exceeds maximum of {chunk_size}")

        collection = await self.search.for_table(table.id, row_write=True)
        operations = (
            (TableTriggerOperation.INSERT, TableTriggerOperation.UPDATE)
            if upsert
            else (TableTriggerOperation.INSERT,)
        )
        table, plan = await self._table_for_write(table.id, *operations)
        if upsert:
            await self._lock_batch_writes(table)
        schema_name = self._get_schema_name()

        sanitized_table_name = self._sanitize_identifier(table.name)

        # Group rows by their column sets to avoid inserting NULL into missing columns.
        rows_by_columns: dict[frozenset[str], list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            normalised_row = self._normalize_row_inputs(table, row, inserting=True)
            rows_by_columns[frozenset(normalised_row.keys())].append(normalised_row)
        audit = await self._row_audit(table)

        column_type_map = {
            column.name: self._sa_type_for_column(SqlType(column.type))
            for column in table.columns
        }

        conn = await self.session.connection()

        total_affected = 0

        # If we need upsert behaviour, fetch the unique index once.
        index: list[str] | None = None
        if upsert:
            index = await self._get_upsert_index(table)

        column_names = [column.name for column in table.columns]
        for col_set, group_rows in rows_by_columns.items():
            # Sanitize column identifiers for this group
            cols = [
                sa.column(
                    self._sanitize_identifier(col),
                    type_=column_type_map.get(col),
                )
                for col in col_set
            ]
            if upsert:
                cols.append(sa.column(_UPDATED_AT_COLUMN))
                # Ensure each row contains the unique index column(s)
                assert index is not None  # mypy / type checker hint
                for row in group_rows:
                    if not all(k in row for k in index):
                        raise ValueError(
                            "Each row to upsert must contain the unique index column"
                        )
            table_obj = sa.table(sanitized_table_name, *cols, schema=schema_name)

            # Each row binds its values, and an upserted row its key too, to
            # find its old row. The rest of the statement, such as its trigger
            # filters, binds the same number however many rows it carries.
            per_row = len(col_set) + len(index or [])
            one_row, _ = self._batch_write_statement(
                table, table_obj, col_set, group_rows[:1], index, plan, audit
            )
            fixed = _bind_count(one_row, conn.dialect) - per_row
            for chunk in itertools.batched(
                group_rows, _rows_per_statement(per_row, fixed)
            ):
                chunk_rows = list(chunk)
                if upsert and collection is not None and collection.enabled:
                    assert index is not None
                    key = index[0]
                    selected = self.search.selected_names(collection, table) - set(
                        index
                    )
                    # Compare unique values in PostgreSQL: JSON/array keys need
                    # not be hashable Python objects. Project only row IDs and a
                    # flag.
                    changed_values = [
                        row[key]
                        for row in chunk_rows
                        if any(row.get(name) is not None for name in selected)
                    ]
                    existing_rows = (
                        await conn.execute(
                            select(
                                sa.column("id"), table_obj.c[key].in_(changed_values)
                            )
                            .select_from(table_obj)
                            .where(
                                table_obj.c[key].in_([row[key] for row in chunk_rows])
                            )
                        )
                    ).all()
                    existing_ids = {row_id for row_id, _ in existing_rows}
                    changed_ids = {
                        row_id for row_id, changed in existing_rows if changed
                    }
                else:
                    existing_ids = set()
                    changed_ids = set()
                write, target = self._batch_write_statement(
                    table, table_obj, col_set, chunk_rows, index, plan, audit
                )
                if target is not None and (plan is not None or audit is not None):
                    # Same error translation as the write: the lock binds the
                    # same values.
                    await _execute_row_write(
                        lock_rows(self.session, table_obj, target), column_names
                    )
                result = await _execute_row_write(conn.execute(write), column_names)
                written = result.scalars().all()
                total_affected += len(written)
                ids = [
                    row_id
                    for row_id in written
                    if row_id not in existing_ids or row_id in changed_ids
                ]
                await self.search.record_rows(collection, ids)

        # Flush once at the end to ensure changes are persisted within the transaction.
        await self.session.flush()
        return total_affected


class TablesService(BaseTablesService):
    """Transactional tables service."""

    @require_scope("table:create")
    async def create_table(
        self, params: TableCreate, *, folder_id: UUID | None = None
    ) -> Table:
        result = await super().create_table(params, folder_id=folder_id)
        await self.session.commit()
        await self.session.refresh(result)
        return result

    @require_scope("table:create")
    async def import_table_from_csv(
        self,
        *,
        contents: bytes,
        filename: str | None = None,
        table_name: str | None = None,
        folder_id: UUID | None = None,
        chunk_size: int = 1000,
    ) -> tuple[Table, int, list[InferredCSVColumn]]:
        """Create a new table by inferring schema and rows from a CSV file."""
        try:
            csv_text = contents.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise TracecatImportError(
                "CSV import requires UTF-8 encoded files"
            ) from exc

        first_pass = StringIO(csv_text)
        reader = csv.DictReader(first_pass)
        headers = reader.fieldnames

        inferer = CSVSchemaInferer.initialise(headers or [])
        for row in reader:
            inferer.observe(row)
        first_pass.close()

        inferred_columns = inferer.result()

        if not inferred_columns:
            raise TracecatImportError("CSV file does not contain any columns")

        raw_table_name = table_name
        if not raw_table_name and filename:
            raw_table_name = Path(filename).stem
        base_table_name = generate_table_name(raw_table_name)
        unique_table_name = await self._find_unique_table_name(base_table_name)

        column_defs = [
            TableColumnCreate(name=column.name, type=column.type)
            for column in inferred_columns
        ]
        table = await self.create_table(
            TableCreate(name=unique_table_name, columns=column_defs),
            folder_id=folder_id,
        )

        second_pass = StringIO(csv_text)
        reader = csv.DictReader(second_pass)

        chunk: list[dict[str, Any]] = []
        rows_inserted = 0
        try:
            for row in reader:
                mapped_row: dict[str, Any] = {}
                for column in inferred_columns:
                    raw_value = row.get(column.original_name)
                    if raw_value is None:
                        mapped_row[column.name] = None
                        continue
                    if isinstance(raw_value, str) and raw_value.strip() == "":
                        if column.type is SqlType.TEXT:
                            mapped_row[column.name] = ""
                        else:
                            mapped_row[column.name] = None
                        continue
                    value_to_convert = raw_value
                    if isinstance(raw_value, str) and column.type is not SqlType.TEXT:
                        value_to_convert = raw_value.strip()
                    try:
                        mapped_row[column.name] = convert_value(
                            value_to_convert, column.type
                        )
                    except TypeError as exc:
                        raise TracecatImportError(
                            f"Cannot convert value {raw_value!r} in column "
                            f"{column.original_name!r} to type {column.type}"
                        ) from exc
                if mapped_row:
                    chunk.append(mapped_row)
                if len(chunk) >= chunk_size:
                    rows_inserted += await self._insert_import_chunk(
                        table, chunk, chunk_size=chunk_size
                    )
                    chunk = []

            if chunk:
                rows_inserted += await self._insert_import_chunk(
                    table, chunk, chunk_size=chunk_size
                )
        except Exception:
            await self._cleanup_failed_import(table)
            raise
        finally:
            second_pass.close()

        await self.session.refresh(table)
        return table, rows_inserted, inferred_columns

    async def _insert_import_chunk(
        self, table: Table, chunk: list[dict[str, Any]], *, chunk_size: int
    ) -> int:
        if not chunk:
            return 0
        try:
            return await self.batch_insert_rows(table, chunk, chunk_size=chunk_size)
        except DBAPIError as exc:
            # Get error message, removing SQL queries that may contain sensitive data
            cause = exc.__cause__ or exc
            message = str(cause).strip()
            if "[SQL:" in message:
                message = message.split("[SQL:", 1)[0].strip()
            if not message:
                message = cause.__class__.__name__
            raise TracecatImportError(
                f"Failed to insert rows into table '{table.name}': {message}"
            ) from exc

    async def _cleanup_failed_import(self, table: Table) -> None:
        try:
            # Use base implementation for internal rollback cleanup so import
            # failure handling does not depend on external delete scope grants.
            await super().delete_table(table)
            await self.session.commit()
        except Exception as cleanup_error:
            logger.error(
                "Failed to clean up table after import failure",
                table_id=str(table.id),
                error=cleanup_error,
            )

    @require_scope("table:update")
    async def update_table(self, table: Table, params: TableUpdate) -> Table:
        result = await super().update_table(table, params)
        await self.session.commit()
        await self.session.refresh(result)
        return result

    @require_scope("table:delete")
    async def delete_table(self, table: Table) -> None:
        await super().delete_table(table)
        await self.session.commit()

    @require_scope("table:create")
    async def insert_row(
        self, table: Table, params: TableRowInsert, *, commit: bool = True
    ) -> dict[str, Any]:
        """Insert a row. ``commit=False`` leaves the row flushed but uncommitted for callers that link it in the same transaction."""
        result = await super().insert_row(table, params)
        if commit:
            await self.session.commit()
        return result

    @require_scope("table:update")
    async def update_row(
        self, table: Table, row_id: UUID, data: dict[str, Any]
    ) -> dict[str, Any]:
        result = await super().update_row(table, row_id, data)
        await self.session.commit()
        return result

    @require_scope("table:delete")
    async def delete_row(self, table: Table, row_id: UUID) -> None:
        await super().delete_row(table, row_id)
        await self.session.commit()

    @require_scope("table:delete")
    async def batch_delete_rows(self, table: Table, row_ids: list[UUID]) -> int:
        result = await super().batch_delete_rows(table, row_ids)
        await self.session.commit()
        return result

    @require_scope("table:update")
    async def batch_update_rows(
        self, table: Table, row_ids: list[UUID], data: dict[str, Any]
    ) -> int:
        result = await super().batch_update_rows(table, row_ids, data)
        await self.session.commit()
        return result

    @require_scope("table:create")
    async def create_column(
        self, table: Table, params: TableColumnCreate
    ) -> TableColumn:
        column = await super().create_column(table, params)
        await self.session.commit()
        await self.session.refresh(column)
        await self.session.refresh(table)
        return column

    @require_scope("table:update")
    async def update_column(
        self, column: TableColumn, params: TableColumnUpdate
    ) -> TableColumn:
        column = await super().update_column(column, params)
        await self.session.commit()
        await self.session.refresh(column)
        return column

    @require_scope("table:delete")
    async def delete_column(self, column: TableColumn) -> None:
        await super().delete_column(column)
        await self.session.commit()

    @require_scope("table:create")
    async def batch_insert_rows(
        self,
        table: Table,
        rows: list[dict[str, Any]],
        *,
        upsert: bool = False,
        chunk_size: int = 1000,
    ) -> int:
        result = await super().batch_insert_rows(
            table, rows, upsert=upsert, chunk_size=chunk_size
        )
        await self.session.commit()
        return result


class TableEditorService(BaseWorkspaceService):
    """Service for editing workspace-scoped tables.

    This is a utility service for DDL operations (add/update/delete columns, rows)
    on tables within a workspace schema.

    The role represents the operator (the user/service performing the action).
    """

    service_name = "table_editor"

    def __init__(
        self,
        session: AsyncSession,
        role: Role | None = None,
        *,
        table_name: str,
        schema_name: str,
    ):
        super().__init__(session, role)
        self.table_name = sanitize_identifier(table_name)
        self.schema_name = schema_name
        self._visible_columns_cache: list[sa.ColumnClause] | None = None

    async def _managed_table(self) -> tuple[BaseTablesService, Table] | None:
        """Delegate managed table writes; custom-field schemas stay independent."""
        service = BaseTablesService(self.session, self.role)
        if self.schema_name != service._get_schema_name():
            return None
        # Read without the search lock. Delegated methods re-read the table and
        # column by id under their own lock, so after a concurrent rename they
        # act on the renamed column; create_column uses this read's table name.
        table = await self.session.scalar(
            select(Table)
            .where(
                Table.workspace_id == self.workspace_id, Table.name == self.table_name
            )
            .options(selectinload(Table.columns))
            .execution_options(populate_existing=True)
        )
        return (service, table) if table is not None else None

    def _full_table_name(self) -> str:
        """Get the full table name for the current role."""
        return f'"{self.schema_name}"."{self.table_name}"'

    def _assert_user_column_name_allowed(self, column_name: str) -> None:
        """Reject operations on internal/system-managed column names."""
        if is_internal_column_name(column_name):
            raise ValueError(f"Column {column_name} is reserved for internal use")

    def _invalidate_visible_columns_cache(self) -> None:
        self._visible_columns_cache = None

    async def _visible_columns(self) -> list[sa.ColumnClause]:
        if self._visible_columns_cache is None:
            reflected_columns = await self.get_columns()
            self._visible_columns_cache = visible_column_clauses(
                [
                    column_name
                    for column in reflected_columns
                    if isinstance((column_name := column.get("name")), str)
                ]
            )
        return self._visible_columns_cache

    async def _get_physical_columns(
        self,
    ) -> Sequence[sa.engine.interfaces.ReflectedColumn]:
        """Get all physical columns for a table, including internal columns."""

        def inspect_columns(
            sync_conn: sa.Connection,
        ) -> Sequence[sa.engine.interfaces.ReflectedColumn]:
            inspector = sa.inspect(sync_conn)
            return inspector.get_columns(self.table_name, schema=self.schema_name)

        conn = await self.session.connection()
        columns = await conn.run_sync(inspect_columns)
        return columns

    async def get_columns(self) -> Sequence[sa.engine.interfaces.ReflectedColumn]:
        """Get user-visible columns for a table."""
        reflected_columns = await self._get_physical_columns()
        return [
            column
            for column in reflected_columns
            if not is_internal_column_name(column.get("name"))
        ]

    @_column_ddl_errors
    async def create_column(self, params: TableColumnCreate) -> None:
        """Add a new column to an existing table.

        Args:
            params: Parameters for the new column

        Returns:
            The created TableColumn metadata object

        Raises:
            ValueError: If the column type is invalid
        """
        if managed := await self._managed_table():
            service, table = managed
            await service.create_column(table, params)
            self._invalidate_visible_columns_cache()
            return

        self._assert_user_column_name_allowed(params.name)
        column_name = validate_identifier(params.name)

        # Validate SQL type first
        if not is_valid_sql_type(params.type):
            raise ValueError(f"Invalid type: {params.type}")

        # Handle default value based on type
        default_value = params.default
        rendered_default = None
        if default_value is not None:
            default_value, rendered_default = prepare_default_value(
                params.type, default_value
            )

        # Build the column definition string
        # Map SELECT -> TEXT, MULTI_SELECT -> JSONB for physical storage
        if params.type is SqlType.SELECT:
            column_type_sql = SqlType.TEXT.value
        elif params.type is SqlType.MULTI_SELECT:
            column_type_sql = SqlType.JSONB.value
        else:
            column_type_sql = params.type.value
        column_def = [f"{quote_identifier(column_name)} {column_type_sql}"]
        if not params.nullable:
            column_def.append("NOT NULL")
        if rendered_default is not None:
            column_def.append(f"DEFAULT {rendered_default}")

        column_def_str = " ".join(column_def)

        # Add the column to the physical table
        conn = await self.session.connection()
        await conn.execute(
            sa.DDL(
                "ALTER TABLE %s ADD COLUMN %s",
                (self._full_table_name(), column_def_str),
            )
        )

        await self.session.flush()
        self._invalidate_visible_columns_cache()

    @_column_ddl_errors
    async def update_column(self, column_name: str, params: TableColumnUpdate) -> None:
        """Update a column in an existing table.

        Args:
            params: Parameters for updating the column

        Returns:
            The updated TableColumn metadata object

        Raises:
            ValueError: If the column type is invalid
            ProgrammingError: If the database operation fails
        """
        self._assert_user_column_name_allowed(column_name)
        if managed := await self._managed_table():
            service, table = managed
            column = next((c for c in table.columns if c.name == column_name), None)
            if column is None:
                raise TracecatNotFoundError("Column not found")
            await service.update_column(column, params)
            self._invalidate_visible_columns_cache()
            return

        self._assert_user_column_name_allowed(column_name)
        set_fields = params.model_dump(exclude_unset=True)
        conn = await self.session.connection()

        sanitized_column_name = validate_identifier(column_name)
        new_name = sanitized_column_name
        full_table_name = self._full_table_name()

        # Execute ALTER statements using safe DDL construction
        if "name" in set_fields:
            if (requested_name := set_fields["name"]) is None:
                set_fields.pop("name")
            else:
                self._assert_user_column_name_allowed(requested_name)
                new_name = validate_identifier(requested_name)
                if requested_name != column_name:
                    await conn.execute(
                        sa.DDL(
                            "ALTER TABLE %s RENAME COLUMN %s TO %s",
                            (
                                full_table_name,
                                quote_identifier(sanitized_column_name),
                                quote_identifier(new_name),
                            ),
                        )
                    )
        if "type" in set_fields:
            new_type = SqlType(set_fields["type"])
            # Map SELECT -> TEXT, MULTI_SELECT -> JSONB for physical storage
            if new_type is SqlType.SELECT:
                column_type_sql = SqlType.TEXT.value
            elif new_type is SqlType.MULTI_SELECT:
                column_type_sql = SqlType.JSONB.value
            else:
                column_type_sql = (
                    "BIGINT" if SqlType(new_type) == SqlType.INTEGER else new_type
                )
            await conn.execute(
                sa.DDL(
                    "ALTER TABLE %s ALTER COLUMN %s TYPE %s",
                    (full_table_name, quote_identifier(new_name), column_type_sql),
                )
            )
        if "nullable" in set_fields:
            constraint = "DROP NOT NULL" if set_fields["nullable"] else "SET NOT NULL"
            await conn.execute(
                sa.DDL(
                    # SAFE f-string: constraint is a controlled literal string ("DROP NOT NULL" or "SET NOT NULL")
                    # No user input is interpolated here - only predefined SQL keywords
                    f"ALTER TABLE %s ALTER COLUMN %s {constraint}",
                    (full_table_name, quote_identifier(new_name)),
                )
            )
        if "default" in set_fields:
            updated_default = set_fields["default"]
            if updated_default is None:
                await conn.execute(
                    sa.DDL(
                        "ALTER TABLE %s ALTER COLUMN %s DROP DEFAULT",
                        (full_table_name, quote_identifier(new_name)),
                    )
                )
            else:
                if "type" in set_fields:
                    default_type = SqlType(set_fields["type"])
                else:
                    physical_column = next(
                        (c for c in await self.get_columns() if c["name"] == new_name),
                        None,
                    )
                    default_type = (
                        SqlType.JSONB
                        if physical_column is not None
                        and isinstance(physical_column["type"], sa.JSON)
                        else SqlType.TEXT
                    )
                normalized_default, formatted_default = prepare_default_value(
                    default_type, updated_default
                )
                set_fields["default"] = normalized_default
                await conn.execute(
                    sa.DDL(
                        "ALTER TABLE %s ALTER COLUMN %s SET DEFAULT %s",
                        (
                            full_table_name,
                            quote_identifier(new_name),
                            formatted_default,
                        ),
                    )
                )

        await self.session.flush()
        self._invalidate_visible_columns_cache()

    @_column_ddl_errors
    async def delete_column(self, column_name: str) -> None:
        """Remove a column from an existing table."""
        self._assert_user_column_name_allowed(column_name)
        if managed := await self._managed_table():
            service, table = managed
            column = next((c for c in table.columns if c.name == column_name), None)
            if column is None:
                raise TracecatNotFoundError("Column not found")
            await service.delete_column(column)
            self._invalidate_visible_columns_cache()
            return

        self._assert_user_column_name_allowed(column_name)
        sanitized_column = validate_identifier(column_name)

        # Drop the column from the physical table using DDL
        conn = await self.session.connection()
        await conn.execute(
            sa.DDL(
                "ALTER TABLE %s DROP COLUMN %s",
                (self._full_table_name(), quote_identifier(sanitized_column)),
            )
        )

        await self.session.flush()
        self._invalidate_visible_columns_cache()

    async def list_rows(
        self,
        *,
        limit: int = 100,
        cursor: str | None = None,
        reverse: bool = False,
    ) -> CursorPaginatedResponse[dict[str, Any]]:
        """List rows with cursor-based pagination ordered by row ID."""
        conn = await self.session.connection()
        stmt = sa.select(*await self._visible_columns()).select_from(
            sa.table(self.table_name, schema=self.schema_name)
        )

        if cursor:
            cursor_data = BaseCursorPaginator.decode_cursor(cursor)
            cursor_id = UUID(cursor_data.id)
            if reverse:
                stmt = stmt.where(sa.column("id") < cursor_id)
            else:
                stmt = stmt.where(sa.column("id") > cursor_id)

        if reverse:
            stmt = stmt.order_by(sa.column("id").desc())
        else:
            stmt = stmt.order_by(sa.column("id").asc())

        stmt = stmt.limit(limit + 1)
        result = await conn.execute(stmt)
        rows = [dict(row) for row in result.mappings().all()]

        has_more = len(rows) > limit
        if has_more:
            rows = rows[:limit]
        has_previous = cursor is not None

        next_cursor: str | None = None
        prev_cursor: str | None = None
        if rows:
            if has_more:
                next_cursor = BaseCursorPaginator.encode_cursor(rows[-1]["id"])
            if cursor:
                prev_cursor = BaseCursorPaginator.encode_cursor(rows[0]["id"])

        if reverse:
            rows = list(reversed(rows))
            next_cursor, prev_cursor = prev_cursor, next_cursor
            has_more, has_previous = has_previous, has_more

        return CursorPaginatedResponse(
            items=rows,
            next_cursor=next_cursor,
            prev_cursor=prev_cursor,
            has_more=has_more,
            has_previous=has_previous,
        )

    async def get_row(self, row_id: UUID) -> dict[str, Any]:
        """Get a row by ID."""
        conn = await self.session.connection()
        stmt = (
            sa.select(*await self._visible_columns())
            .select_from(sa.table(self.table_name, schema=self.schema_name))
            .where(sa.column("id") == row_id)
        )
        result = await conn.execute(stmt)
        row = result.mappings().first()
        if row is None:
            raise TracecatNotFoundError(
                f"Row {row_id} not found in table {self.table_name}"
            )
        return dict(row)

    async def insert_row(self, params: TableRowInsert) -> dict[str, Any]:
        """Insert a new row into the table.

        Args:
            params: The row data to insert

        Returns:
            A mapping containing the inserted row data
        """
        for column_name in params.data:
            self._assert_user_column_name_allowed(column_name)
        if managed := await self._managed_table():
            service, table = managed
            return await service.insert_row(table, params)

        conn = await self.session.connection()

        row_data = params.data
        for column_name in row_data:
            self._assert_user_column_name_allowed(column_name)
        reflected_columns = await self.get_columns()
        col_map = {c["name"]: c for c in reflected_columns}
        visible_columns = visible_column_clauses(list(col_map))

        value_clauses: dict[str, sa.BindParameter] = {}
        cols = []
        for col, value in row_data.items():
            column_info = col_map.get(col)
            if column_info is None:
                raise ValueError(
                    f"Column '{col}' does not exist in table {self.table_name}"
                )
            column_type = column_info["type"]
            if value is None:
                coerced_value = None
            elif isinstance(column_type, sa.Date):
                coerced_value = coerce_to_date(value)
            elif getattr(column_type, "timezone", False):
                coerced_value = coerce_to_utc_datetime(value)
            else:
                coerced_value = value
            value_clauses[col] = sa.bindparam(col, coerced_value, type_=column_type)
            cols.append(sa.column(sanitize_identifier(col)))

        stmt = (
            sa.insert(sa.table(self.table_name, *cols, schema=self.schema_name))
            .values(**value_clauses)
            .returning(*visible_columns)
        )
        result = await _execute_row_write(
            conn.execute(stmt), visible_column_names(list(col_map))
        )
        await self.session.flush()
        row = result.mappings().one()
        return dict(row)

    async def update_row(self, row_id: UUID, data: dict[str, Any]) -> dict[str, Any]:
        """Update an existing row in the table.

        Args:
            row_id: The ID of the row to update
            data: Dictionary of column names and values to update

        Returns:
            The updated row data

        Raises:
            TracecatNotFoundError: If the row does not exist
        """
        for column_name in data:
            self._assert_user_column_name_allowed(column_name)
        if managed := await self._managed_table():
            service, table = managed
            return await service.update_row(table, row_id, data)

        conn = await self.session.connection()
        for column_name in data:
            self._assert_user_column_name_allowed(column_name)
        reflected_columns = await self.get_columns()
        col_map = {c["name"]: c for c in reflected_columns}
        visible_columns = visible_column_clauses(list(col_map))

        # Build update statement using SQLAlchemy
        value_clauses: dict[str, sa.BindParameter] = {}
        cols = []
        for column_name, value in data.items():
            column_info = col_map.get(column_name)
            if column_info is None:
                raise ValueError(
                    f"Column '{column_name}' does not exist in table {self.table_name}"
                )
            column_type = column_info["type"]
            if value is None:
                coerced_value = None
            elif isinstance(column_type, sa.Date):
                coerced_value = coerce_to_date(value)
            elif getattr(column_type, "timezone", False):
                coerced_value = coerce_to_utc_datetime(value)
            else:
                coerced_value = value
            cols.append(sa.column(sanitize_identifier(column_name)))
            value_clauses[column_name] = sa.bindparam(
                column_name, coerced_value, type_=column_type
            )

        update_values: dict[str, Any] = dict(value_clauses)
        if _UPDATED_AT_COLUMN in col_map and _UPDATED_AT_COLUMN not in update_values:
            cols.append(sa.column(_UPDATED_AT_COLUMN))
            update_values[_UPDATED_AT_COLUMN] = _updated_at_now()
        stmt = (
            sa.update(sa.table(self.table_name, *cols, schema=self.schema_name))
            .where(sa.column("id") == row_id)
            .values(**update_values)
            .returning(*visible_columns)
        )

        result = await _execute_row_write(
            conn.execute(stmt), visible_column_names(list(col_map))
        )
        await self.session.flush()

        try:
            row = result.mappings().one()
        except NoResultFound:
            raise TracecatNotFoundError(
                f"Row {row_id} not found in table {self.table_name}"
            ) from None

        return dict(row)

    async def delete_row(self, row_id: UUID) -> None:
        """Delete a row from the table."""
        if managed := await self._managed_table():
            service, table = managed
            await service.delete_row(table, row_id)
            return

        conn = await self.session.connection()
        table_clause = sa.table(self.table_name, schema=self.schema_name)
        stmt = sa.delete(table_clause).where(sa.column("id") == row_id)
        await conn.execute(stmt)
        await self.session.flush()
