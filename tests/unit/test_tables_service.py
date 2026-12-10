import csv
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from io import StringIO
from typing import Any, Literal
from uuid import UUID, uuid4

import meteorjson as orjson
import pytest
import sqlalchemy as sa
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config
from tracecat.auth.types import Role
from tracecat.authz.scopes import EDITOR_SCOPES, VIEWER_SCOPES
from tracecat.db.models import Table, TableColumn, Workspace
from tracecat.exceptions import (
    TracecatAuthorizationError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.logger import logger
from tracecat.pagination import CursorPaginationParams
from tracecat.query.aggregations import (
    AggFunction,
    AggSpec,
    GroupBySpec,
    TimeBucket,
)
from tracecat.query.errors import TracecatQueryTimeoutError
from tracecat.query.filters import Condition, FilterOp, FilterValue
from tracecat.tables.common import (
    ColumnHasDuplicateValuesError,
    handle_default_value,
    parse_postgres_default,
    to_sql_clause,
)
from tracecat.tables.enums import SqlType
from tracecat.tables.exceptions import TableRowError
from tracecat.tables.importer import CSVImporter
from tracecat.tables.schemas import (
    TableAggregateRequest,
    TableColumnCreate,
    TableColumnUpdate,
    TableCreate,
    TableRowInsert,
    TableUpdate,
)
from tracecat.tables.service import (
    DYNAMIC_WORKSPACE_TENANT_COLUMN,
    BaseTablesService,
    TableEditorService,
    TablesService,
    is_internal_column_name,
    sanitize_identifier,
    validate_identifier,
    visible_column_names,
)

pytestmark = pytest.mark.usefixtures("db")

SPECIAL_TEXT_DEFAULT = "C:\\temp\\new 'single' \"double\" \\' 100% :name"
SPECIAL_JSON_DEFAULT = {
    "quote": 'say "hi"',
    "path": "C:\\temp\\new",
    "single": "O'Brien",
    "escaped": '{"inner": "\\"x\\""}',
    "percent": "100%",
}


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """Disable MinIO-dependent workflow bucket setup for these tests."""
    yield


@pytest.fixture(scope="function")
async def tables_service(session: AsyncSession, svc_admin_role: Role) -> TablesService:
    """Fixture to create a TablesService instance using an admin role."""
    return TablesService(session=session, role=svc_admin_role)


@pytest.fixture(scope="function")
async def other_workspace(session: AsyncSession, svc_workspace: Workspace) -> Workspace:
    """Secondary workspace for cross-workspace isolation tests."""
    workspace = Workspace(
        name="other-tables-workspace",
        organization_id=svc_workspace.organization_id,
    )
    session.add(workspace)
    await session.commit()
    await session.refresh(workspace)
    return workspace


@pytest.fixture(scope="function")
async def other_admin_role(svc_admin_role: Role, other_workspace: Workspace) -> Role:
    """Org admin role scoped to the secondary workspace."""
    return svc_admin_role.model_copy(
        update={
            "workspace_id": other_workspace.id,
            "organization_id": other_workspace.organization_id,
            "user_id": uuid4(),
        }
    )


@pytest.fixture(scope="function")
async def other_tables_service(
    session: AsyncSession, other_admin_role: Role
) -> TablesService:
    """TablesService instance scoped to the secondary workspace."""
    return TablesService(session=session, role=other_admin_role)


@pytest.fixture(scope="function")
async def svc_editor_role(svc_workspace) -> Role:  # type: ignore[override]
    """Workspace editor role for tables tests."""
    return Role(
        type="user",
        workspace_id=svc_workspace.id,
        organization_id=svc_workspace.organization_id,
        user_id=uuid4(),
        service_id="tracecat-api",
        scopes=EDITOR_SCOPES,
    )


@pytest.fixture(scope="function")
async def tables_service_editor(
    session: AsyncSession, svc_editor_role: Role
) -> TablesService:
    """TablesService bound to a workspace editor role."""
    return TablesService(session=session, role=svc_editor_role)


@pytest.fixture(scope="function")
async def tables_service_basic(session: AsyncSession, svc_role: Role) -> TablesService:
    """TablesService bound to a basic member without workspace role."""
    return TablesService(
        session=session,
        role=svc_role.model_copy(update={"scopes": VIEWER_SCOPES}),
    )


# New fixture to create a table with 'name' and 'age' columns for row tests
@pytest.fixture
async def table(tables_service: TablesService) -> Table:
    """Fixture to create a table and add two columns ('name' and 'age') for row tests."""
    # Now create_table handles columns directly
    table = await tables_service.create_table(
        TableCreate(
            name="row_table",
            columns=[
                TableColumnCreate(
                    name="name", type=SqlType.TEXT, nullable=True, default=None
                ),
                TableColumnCreate(
                    name="age", type=SqlType.INTEGER, nullable=True, default=None
                ),
            ],
        )
    )
    return table


async def _list_rows_page(
    tables_service: TablesService,
    table: Table,
    *,
    limit: int = 100,
    cursor: str | None = None,
    reverse: bool = False,
):
    """List rows in tests using cursor semantics with deterministic ordering."""
    return await tables_service.list_rows(
        table,
        params=CursorPaginationParams(
            limit=limit,
            cursor=cursor,
            reverse=reverse,
        ),
        order_by="created_at",
        sort="asc",
    )


async def _list_rows(
    tables_service: TablesService,
    table: Table,
    *,
    limit: int = 100,
    cursor: str | None = None,
    reverse: bool = False,
) -> list[dict[str, Any]]:
    """List rows in tests using cursor semantics."""
    rows: list[dict[str, Any]] = []
    next_cursor = cursor

    while len(rows) < limit:
        page_limit = min(limit - len(rows), config.TRACECAT__LIMIT_CURSOR_MAX)
        page = await _list_rows_page(
            tables_service,
            table,
            limit=page_limit,
            cursor=next_cursor,
            reverse=reverse,
        )
        rows.extend(page.items)
        if not page.has_more or page.next_cursor is None:
            break
        next_cursor = page.next_cursor

    return rows


@pytest.mark.anyio
class TestTablesService:
    async def test_internal_column_name_check_is_case_insensitive(self) -> None:
        """Internal column detection should normalize case for reserved namespaces."""
        assert is_internal_column_name("__tc_workspace_id") is True
        assert is_internal_column_name("__TC_workspace_id") is True
        assert is_internal_column_name("__tc_shadow") is True
        assert is_internal_column_name("user_field") is False

    async def test_create_and_get_table(self, tables_service: TablesService) -> None:
        """Test creating a table and retrieving it by name and id."""
        # Create a table using TableCreate
        table_create = TableCreate(name="test_table")
        created_table = await tables_service.create_table(table_create)

        # Retrieve by name
        retrieved_table = await tables_service.get_table_by_name("test_table")
        assert retrieved_table.id == created_table.id
        assert retrieved_table.name == created_table.name

        # Retrieve by id
        retrieved_by_id = await tables_service.get_table(created_table.id)
        assert retrieved_by_id.id == created_table.id

    async def test_create_table_with_keyword_name(
        self, tables_service: TablesService
    ) -> None:
        """Creating a keyword-named table should still succeed."""
        created_table = await tables_service.create_table(TableCreate(name="user"))

        retrieved_table = await tables_service.get_table_by_name("user")
        assert retrieved_table.id == created_table.id

    async def test_get_table_by_name_rejects_invalid_alias(
        self, tables_service: TablesService
    ) -> None:
        """Invalid external names should not alias to a different stored table name."""
        await tables_service.create_table(TableCreate(name="badname"))

        with pytest.raises(ValueError, match="Identifier must"):
            await tables_service.get_table_by_name("bad-name")

    async def test_get_table_by_name_allows_exact_legacy_metadata_name(
        self, tables_service: TablesService
    ) -> None:
        """Legacy metadata names should still resolve when matched exactly."""
        table = await tables_service.create_table(TableCreate(name="legacyname"))
        table.name = "legacy-name"
        await tables_service.session.flush()

        resolved = await tables_service.get_table_by_name("legacy-name")
        assert resolved.id == table.id

    async def test_editor_can_create_table(
        self, tables_service_editor: TablesService
    ) -> None:
        """Workspace editors should be allowed to create tables."""

        table = await tables_service_editor.create_table(
            TableCreate(name="editor_table")
        )
        fetched = await tables_service_editor.get_table(table.id)
        assert fetched.name == "editor_table"

    async def test_editor_cannot_delete_table(
        self, tables_service_editor: TablesService, tables_service: TablesService
    ) -> None:
        """Workspace editors should not be allowed to delete tables (admin only)."""

        table = await tables_service.create_table(TableCreate(name="editor_nodelete"))
        with pytest.raises(TracecatAuthorizationError):
            await tables_service_editor.delete_table(table)

    async def test_basic_member_cannot_create_table(
        self, tables_service_basic: TablesService
    ) -> None:
        """Members lacking a workspace role should be rejected for DDL."""

        with pytest.raises(TracecatAuthorizationError):
            await tables_service_basic.create_table(TableCreate(name="blocked_table"))

    async def test_create_table_with_columns(
        self, tables_service: TablesService
    ) -> None:
        """Test that create_table actually creates columns when specified.

        This test ensures the bug is fixed where create_table was not
        creating columns despite them being in the TableCreate params.
        """
        # Create a table with columns
        table_create = TableCreate(
            name="test_table_with_cols",
            columns=[
                TableColumnCreate(
                    name="username",
                    type=SqlType.TEXT,
                    nullable=False,
                ),
                TableColumnCreate(
                    name="email",
                    type=SqlType.TEXT,
                    nullable=True,
                ),
                TableColumnCreate(
                    name="score",
                    type=SqlType.INTEGER,
                    nullable=True,
                    default=0,
                ),
            ],
        )
        created_table = await tables_service.create_table(table_create)

        # Retrieve the table with columns
        retrieved_table = await tables_service.get_table(created_table.id)

        # Verify all columns were created
        assert len(retrieved_table.columns) == 3

        # Check column names
        column_names = {col.name for col in retrieved_table.columns}
        assert "username" in column_names
        assert "email" in column_names
        assert "score" in column_names

        # Verify column properties
        for col in retrieved_table.columns:
            if col.name == "username":
                assert col.type == SqlType.TEXT.value
                assert col.nullable is False
            elif col.name == "email":
                assert col.type == SqlType.TEXT.value
                assert col.nullable is True
            elif col.name == "score":
                assert col.type == SqlType.INTEGER.value
                assert col.nullable is True
                assert col.default == "0"  # Default values are stored as strings

    async def test_import_table_from_csv(self, tables_service: TablesService) -> None:
        """Importing a CSV should create table, columns, and rows."""
        csv_content = "\n".join(
            [
                "Full Name,Age,Active,Joined",
                "Alice,30,true,2024-01-01T12:00:00Z",
                "Bob,25,false,2024-01-02",
            ]
        )

        (
            table,
            rows_inserted,
            inferred_columns,
        ) = await tables_service.import_table_from_csv(
            contents=csv_content.encode(),
            filename="People.csv",
        )

        assert table.name == "people"
        assert rows_inserted == 2
        mapping = {col.original_name: col.name for col in inferred_columns}
        assert mapping["Full Name"] == "fullname"
        assert mapping["Age"] == "age"
        assert mapping["Active"] == "active"

        retrieved_table = await tables_service.get_table(table.id)
        rows = await _list_rows(tables_service, retrieved_table)
        assert len(rows) == 2
        rows_by_name = {row["fullname"]: row for row in rows}
        assert rows_by_name.keys() == {"Alice", "Bob"}
        assert isinstance(rows_by_name["Alice"]["age"], int)
        assert isinstance(rows_by_name["Alice"]["active"], bool)
        assert isinstance(rows_by_name["Bob"]["age"], int)
        assert isinstance(rows_by_name["Bob"]["active"], bool)

        second_table, _, _ = await tables_service.import_table_from_csv(
            contents=csv_content.encode(),
            filename="People.csv",
        )
        assert second_table.name == "people_1"

    async def test_import_table_from_csv_json_arrays(
        self, tables_service: TablesService
    ) -> None:
        """JSON array cells should be stored as JSONB instead of plain text."""
        csv_content = "\n".join(
            [
                "Name,Tags",
                'Widget,"[""foo"", ""bar""]"',
            ]
        )

        table, inserted, inferred_columns = await tables_service.import_table_from_csv(
            contents=csv_content.encode(),
            filename="JsonArrays.csv",
        )

        assert inserted == 1
        tags_column = next(
            column for column in inferred_columns if column.original_name == "Tags"
        )
        assert tags_column.type is SqlType.JSONB

        retrieved_table = await tables_service.get_table(table.id)
        rows = await _list_rows(tables_service, retrieved_table)
        assert len(rows) == 1
        row = rows[0]
        assert row["name"] == "Widget"
        assert row["tags"] == ["foo", "bar"]

    async def test_import_table_handles_empty_numeric_values(
        self, tables_service: TablesService
    ) -> None:
        """Empty cells in numeric columns should be treated as NULL."""
        csv_content = "\n".join(
            [
                "Name,Age",
                "Alice,",
                "Bob,42",
            ]
        )

        table, _, _ = await tables_service.import_table_from_csv(
            contents=csv_content.encode(),
            filename="Ages.csv",
        )

        retrieved_table = await tables_service.get_table(table.id)
        rows = await _list_rows(tables_service, retrieved_table)
        assert len(rows) == 2
        rows_by_name = {row["name"]: row for row in rows}
        assert rows_by_name["Alice"]["age"] is None
        assert rows_by_name["Bob"]["age"] == 42

    async def test_import_table_from_csv_honors_chunk_size(
        self, tables_service: TablesService
    ) -> None:
        """Imports should allow larger chunk sizes without hitting the default cap."""

        header = "name"
        total_rows = 1500
        rows = [f"row_{i}" for i in range(total_rows)]
        csv_content = "\n".join([header, *rows])

        table, inserted, _ = await tables_service.import_table_from_csv(
            contents=csv_content.encode(),
            filename="Large.csv",
            chunk_size=total_rows,
        )

        assert inserted == total_rows

        retrieved_table = await tables_service.get_table(table.id)
        actual_rows = await _list_rows(
            tables_service, retrieved_table, limit=total_rows
        )
        assert len(actual_rows) == total_rows

    async def test_update_table(self, tables_service: TablesService) -> None:
        """Test updating table metadata."""
        # Create table
        table = await tables_service.create_table(TableCreate(name="updatable_table"))

        # Update the table using TableUpdate
        update_params = TableUpdate(name="updated_table")
        updated_table = await tables_service.update_table(table, update_params)

        # Verify update
        assert updated_table.name == "updated_table"

        # Retrieve the updated table
        retrieved_table = await tables_service.get_table(updated_table.id)
        assert retrieved_table.name == "updated_table"

    async def test_delete_table(self, tables_service: TablesService) -> None:
        """Test deleting a table and expecting a not found error on retrieval."""
        # Create table
        table = await tables_service.create_table(TableCreate(name="deletable_table"))

        # Delete the table
        await tables_service.delete_table(table)

        # Attempt to retrieve the table; should raise TracecatNotFoundError
        with pytest.raises(TracecatNotFoundError):
            await tables_service.get_table_by_name("deletable_table")

    async def test_iter_rows_csv_round_trips_through_importer(
        self, tables_service: TablesService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """CSV export should page through all rows and re-import unchanged."""
        monkeypatch.setattr(config, "TRACECAT__LIMIT_CURSOR_MAX", 2)
        columns = [
            TableColumnCreate(name="note", type=SqlType.TEXT),
            TableColumnCreate(name="count", type=SqlType.INTEGER),
            TableColumnCreate(name="score", type=SqlType.NUMERIC),
            TableColumnCreate(name="active", type=SqlType.BOOLEAN),
            TableColumnCreate(name="seen_at", type=SqlType.TIMESTAMPTZ),
            TableColumnCreate(name="day", type=SqlType.DATE),
            TableColumnCreate(name="payload", type=SqlType.JSONB),
            TableColumnCreate(
                name="labels", type=SqlType.MULTI_SELECT, options=["a", "b"]
            ),
        ]
        source = await tables_service.create_table(
            TableCreate(name="csv_export_source", columns=columns)
        )
        source = await tables_service.get_table(source.id)
        rows: list[dict[str, Any]] = [
            {
                "note": 'comma, "quote"\nnewline',
                "count": 3,
                "score": Decimal("1.5"),
                "active": True,
                "seen_at": datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC),
                "day": date(2024, 1, 2),
                "payload": {"nested": [1, "two"]},
                "labels": ["a", "b"],
            },
            {"note": "second", "active": False, "payload": "plain"},
            {"note": "third"},
        ]
        for row in rows:
            await tables_service.insert_row(source, TableRowInsert(data=row))

        csv_text = "".join(
            [chunk async for chunk in tables_service.iter_rows_csv(source)]
        )
        header = csv_text.splitlines()[0]
        assert header == "note,count,score,active,seen_at,day,payload,labels"

        target = await tables_service.create_table(
            TableCreate(name="csv_export_target", columns=columns)
        )
        target = await tables_service.get_table(target.id)
        importer = CSVImporter(target.columns)
        mapping = {column.name: column.name for column in columns}
        parsed = [
            importer.map_row(row, mapping) for row in csv.DictReader(StringIO(csv_text))
        ]
        await importer.process_chunk(parsed, tables_service, target)

        def user_values(table_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
            values = [
                {column.name: row[column.name] for column in columns}
                for row in table_rows
            ]
            return sorted(values, key=lambda row: row["note"])

        assert user_values(await _list_rows(tables_service, target)) == user_values(
            await _list_rows(tables_service, source)
        )


class TestParsePostgresDefault:
    @pytest.fixture
    def parse_default(self):
        return parse_postgres_default

    @pytest.mark.parametrize(
        "raw,expected",
        [
            (None, None),
            ("'attack'::text", "attack"),
            ("'O''Brien'::text", "O'Brien"),
            ("0::integer", "0"),
            ("true::boolean", "true"),
            ("'2024-01-01'::timestamp", "2024-01-01"),
            ("'2024-01-01 00:00:00+00'::timestamptz", "2024-01-01 00:00:00+00"),
            ("'foo'::pg_catalog.text", "foo"),
            ("'bar'::character varying", "bar"),
            ("'X'::text[]", "X"),
            ("'keep::inside'::text", "keep::inside"),
            ("'double'::text::text", "double"),
            ("'endswith::'::text", "endswith::"),
            ("'yes'", "yes"),
            ("42", "42"),
            # Should not strip inner casts when not at end
            ("nextval('seq'::regclass)", "nextval('seq'::regclass)"),
            # Should strip only a trailing cast on the whole expression
            ("nextval('seq'::regclass)::text", "nextval('seq'::regclass)"),
            # Trailing whitespace after cast should still be removed
            ("'abc'::text   ", "abc"),
        ],
    )
    def test_parse_postgres_default_variants(
        self, parse_default, raw: str | None, expected: str | None
    ) -> None:
        assert parse_default(raw) == expected


class TestHandleDefaultValue:
    @pytest.mark.parametrize(
        ("sql_type", "default", "expected"),
        [
            pytest.param(
                SqlType.TEXT,
                "O'Brien",
                "E'O''Brien'",
                id="text-escapes-single-quote",
            ),
            pytest.param(
                SqlType.SELECT,
                "O'Brien",
                "E'O''Brien'",
                id="select-escapes-single-quote",
            ),
            pytest.param(
                SqlType.INTEGER,
                "42",
                "42",
                id="integer-literal",
            ),
            pytest.param(
                SqlType.NUMERIC,
                "3.14159",
                "3.14159",
                id="numeric-literal",
            ),
            pytest.param(
                SqlType.JSONB,
                {"author": "O'Brien"},
                "E'{\"author\":\"O''Brien\"}'::jsonb",
                id="jsonb-literal",
            ),
        ],
    )
    def test_formats_literal_safe_defaults(
        self, sql_type: SqlType, default: Any, expected: str
    ) -> None:
        assert handle_default_value(sql_type, default) == expected

    @pytest.mark.parametrize(
        ("sql_type", "default", "error_message"),
        [
            pytest.param(
                SqlType.INTEGER,
                "1 + 2",
                "Invalid integer default value",
                id="integer-expression",
            ),
            pytest.param(
                SqlType.INTEGER,
                "Infinity",
                "Invalid integer default value",
                id="integer-infinity",
            ),
            pytest.param(
                SqlType.INTEGER,
                "1e500000",
                "Invalid integer default value",
                id="integer-out-of-range-exponent",
            ),
            pytest.param(
                SqlType.NUMERIC,
                "1 / 0.5",
                "Invalid numeric default value",
                id="numeric-expression",
            ),
            pytest.param(
                SqlType.NUMERIC,
                "Infinity",
                "Invalid numeric default value",
                id="numeric-infinity",
            ),
        ],
    )
    def test_rejects_non_literal_defaults(
        self, sql_type: SqlType, default: Any, error_message: str
    ) -> None:
        with pytest.raises(ValueError, match=error_message):
            handle_default_value(sql_type, default)

    def test_text_sql_injection_payload_is_rendered_as_literal(self) -> None:
        payload = "'; SELECT pg_sleep(1); --"
        assert (
            handle_default_value(SqlType.TEXT, payload)
            == "E'''; SELECT pg_sleep(1); --'"
        )

    def test_jsonb_sql_injection_payload_is_rendered_as_literal(self) -> None:
        payload = {"query": "'; SELECT pg_sleep(1); --"}
        rendered = handle_default_value(SqlType.JSONB, payload)
        assert rendered.startswith("E'")
        assert rendered.endswith("'::jsonb")
        assert "SELECT pg_sleep(1)" in rendered


class TestSanitizeIdentifier:
    @pytest.mark.parametrize(
        ("identifier", "expected"),
        [
            ("display_name", "display_name"),
            ("bad-name", "badname"),
            ('";drop', "drop"),
        ],
    )
    def test_normalizes_identifiers(self, identifier: str, expected: str) -> None:
        assert sanitize_identifier(identifier) == expected

    @pytest.mark.parametrize("identifier", ["", '";drop', "123field"])
    def test_rejects_identifiers_without_valid_sql_shape(self, identifier: str) -> None:
        with pytest.raises(ValueError):
            validate_identifier(identifier)


@pytest.mark.anyio
class TestTableColumns:
    async def test_create_and_get_column(self, tables_service: TablesService) -> None:
        """Test adding a column to a table and retrieving it by its ID."""
        # Create a table first
        table = await tables_service.create_table(TableCreate(name="column_table"))

        # Create a new column using TableColumnCreate
        col_create = TableColumnCreate(
            name="age", type=SqlType.INTEGER, nullable=True, default=None
        )
        column = await tables_service.create_column(table, col_create)

        # Retrieve the column by id
        retrieved_col = await tables_service.get_column(table.id, column.id)
        assert retrieved_col.id == column.id
        assert retrieved_col.name == "age"
        assert retrieved_col.type == SqlType.INTEGER

    async def test_create_column_rejects_internal_namespace(
        self, tables_service: TablesService
    ) -> None:
        """TablesService should reject creating internal/system-managed columns."""
        table = await tables_service.create_table(
            TableCreate(name="create_internal_column_reject")
        )

        with pytest.raises(ValueError, match="reserved for internal use"):
            await tables_service.create_column(
                table,
                TableColumnCreate(
                    name=DYNAMIC_WORKSPACE_TENANT_COLUMN,
                    type=SqlType.TEXT,
                ),
            )

        with pytest.raises(ValueError, match="reserved for internal use"):
            await tables_service.create_column(
                table,
                TableColumnCreate(name="__tc_shadow", type=SqlType.TEXT),
            )

    async def test_delete_column(self, tables_service: TablesService) -> None:
        """Test deleting a column from a table and ensuring it is removed."""
        # Create table and add a column
        table = await tables_service.create_table(
            TableCreate(name="delete_column_table")
        )
        col_create = TableColumnCreate(
            name="temp_column", type=SqlType.TEXT, nullable=True, default=None
        )
        column = await tables_service.create_column(table, col_create)

        # Delete the column
        await tables_service.delete_column(column)

        # Attempt to retrieve the deleted column; should raise TracecatNotFoundError
        with pytest.raises(TracecatNotFoundError):
            await tables_service.get_column(table.id, column.id)

    async def test_update_column(self, tables_service: TablesService) -> None:
        """Test updating a column's properties."""
        # Create a table first
        table = await tables_service.create_table(
            TableCreate(name="update_column_table")
        )

        # Create initial column
        col_create = TableColumnCreate(
            name="old_name", type=SqlType.TEXT, nullable=True
        )
        column = await tables_service.create_column(table, col_create)

        # Update the column with new properties
        col_update = TableColumnUpdate(
            name="new_name", nullable=False, default="default_value"
        )
        updated_column = await tables_service.update_column(column, col_update)

        # Verify the updates
        assert updated_column.name == "new_name"
        assert updated_column.nullable is False
        assert updated_column.default == "default_value"
        # Type should remain unchanged
        assert updated_column.type == SqlType.TEXT

        # Verify by retrieving the column again
        retrieved_column = await tables_service.get_column(table.id, column.id)
        assert retrieved_column.name == "new_name"
        assert retrieved_column.nullable is False
        assert retrieved_column.default == "default_value"
        assert retrieved_column.type == SqlType.TEXT

    async def test_update_column_rejects_internal_namespace(
        self, tables_service: TablesService
    ) -> None:
        """TablesService should reject operating on internal/system-managed columns."""
        table = await tables_service.create_table(
            TableCreate(name="update_internal_column_reject")
        )
        column = await tables_service.create_column(
            table,
            TableColumnCreate(name="nickname", type=SqlType.TEXT, nullable=True),
        )

        column.name = DYNAMIC_WORKSPACE_TENANT_COLUMN
        with pytest.raises(ValueError, match="reserved for internal use"):
            await tables_service.update_column(
                column,
                TableColumnUpdate(name="display_name"),
            )

        column.name = "nickname"
        with pytest.raises(ValueError, match="reserved for internal use"):
            await tables_service.update_column(
                column,
                TableColumnUpdate(name="__TC_workspace_id"),
            )

    async def test_update_column_ignores_null_rename(
        self, tables_service: TablesService
    ) -> None:
        """TablesService should treat explicit null rename payloads as no-ops."""
        table = await tables_service.create_table(
            TableCreate(name="reject_null_column_rename")
        )
        column = await tables_service.create_column(
            table,
            TableColumnCreate(name="nickname", type=SqlType.TEXT, nullable=True),
        )

        updated = await tables_service.update_column(
            column, TableColumnUpdate(name=None)
        )

        assert updated.name == "nickname"

    async def test_update_column_default_with_single_quote(
        self, tables_service: TablesService
    ) -> None:
        """TablesService updates should safely apply quoted defaults."""
        table = await tables_service.create_table(
            TableCreate(name="quoted_default_update")
        )
        column = await tables_service.create_column(
            table,
            TableColumnCreate(name="nickname", type=SqlType.TEXT, nullable=True),
        )

        await tables_service.update_column(
            column,
            TableColumnUpdate(name="display_name", default="O'Brien"),
        )
        updated_column = await tables_service.get_column(table.id, column.id)
        assert updated_column.default == "O'Brien"

        inserted = await tables_service.insert_row(table, TableRowInsert(data={}))
        assert inserted["display_name"] == "O'Brien"

    async def test_table_editor_create_column_rejects_internal_name(
        self, tables_service: TablesService
    ) -> None:
        """Editor column creation should reject internal/system-managed names."""
        table = await tables_service.create_table(
            TableCreate(name="editor_reject_internal_create")
        )
        editor = TableEditorService(
            tables_service.session,
            tables_service.role,
            table_name=table.name,
            schema_name=tables_service._get_schema_name(),
        )

        with pytest.raises(ValueError, match="reserved for internal use"):
            await editor.create_column(
                TableColumnCreate(
                    name=DYNAMIC_WORKSPACE_TENANT_COLUMN,
                    type=SqlType.TEXT,
                )
            )

        with pytest.raises(ValueError, match="reserved for internal use"):
            await editor.create_column(
                TableColumnCreate(name="__tc_shadow", type=SqlType.TEXT)
            )

    async def test_table_editor_update_column_rejects_internal_name(
        self, tables_service: TablesService
    ) -> None:
        """Editor column updates should reject internal/system-managed names."""
        table = await tables_service.create_table(
            TableCreate(
                name="editor_reject_internal_update",
                columns=[
                    TableColumnCreate(name="nickname", type=SqlType.TEXT),
                ],
            )
        )
        editor = TableEditorService(
            tables_service.session,
            tables_service.role,
            table_name=table.name,
            schema_name=tables_service._get_schema_name(),
        )

        with pytest.raises(ValueError, match="reserved for internal use"):
            await editor.update_column(
                DYNAMIC_WORKSPACE_TENANT_COLUMN,
                TableColumnUpdate(name="display_name"),
            )

        with pytest.raises(ValueError, match="reserved for internal use"):
            await editor.update_column(
                "nickname",
                TableColumnUpdate(name="__TC_workspace_id"),
            )

    async def test_update_column_handles_legacy_metadata_name(
        self, tables_service: TablesService
    ) -> None:
        """Legacy metadata names should still resolve to the physical column."""
        table = await tables_service.create_table(
            TableCreate(name="legacy_column_name")
        )
        column = await tables_service.create_column(
            table,
            TableColumnCreate(name="badname", type=SqlType.TEXT, nullable=True),
        )
        column.name = "bad-name"
        await tables_service.session.flush()

        updated_column = await tables_service.update_column(
            column,
            TableColumnUpdate(name="display_name"),
        )

        assert updated_column.name == "display_name"

    async def test_create_column_sql_injection_payload_is_stored_as_text_literal(
        self, tables_service: TablesService
    ) -> None:
        """Text defaults that look like SQL must round-trip as plain text."""
        payload = "'; SELECT pg_sleep(1); --"
        table = await tables_service.create_table(
            TableCreate(name="default_sql_injection_create")
        )

        column = await tables_service.create_column(
            table,
            TableColumnCreate(
                name="notes",
                type=SqlType.TEXT,
                nullable=True,
                default=payload,
            ),
        )

        assert column.default == payload
        inserted = await tables_service.insert_row(table, TableRowInsert(data={}))
        assert inserted["notes"] == payload

    @pytest.mark.parametrize(
        ("sql_type", "default"),
        [
            pytest.param(SqlType.TEXT, SPECIAL_TEXT_DEFAULT, id="text"),
            pytest.param(SqlType.JSONB, SPECIAL_JSON_DEFAULT, id="jsonb"),
        ],
    )
    async def test_column_defaults_round_trip_quotes_and_backslashes(
        self, tables_service: TablesService, sql_type: SqlType, default: Any
    ) -> None:
        """Quotes, backslashes and escaped JSON quotes survive create and update DDL."""
        table = await tables_service.create_table(
            TableCreate(name=f"special_default_{sql_type.value.lower()}")
        )
        created = await tables_service.create_column(
            table,
            TableColumnCreate(
                name="created", type=sql_type, nullable=True, default=default
            ),
        )
        updated = await tables_service.create_column(
            table, TableColumnCreate(name="updated", type=sql_type, nullable=True)
        )
        await tables_service.update_column(updated, TableColumnUpdate(default=default))
        editor = TableEditorService(
            tables_service.session,
            tables_service.role,
            table_name=table.name,
            schema_name=tables_service._get_schema_name(),
        )
        await editor.create_column(
            TableColumnCreate(
                name="editor", type=sql_type, nullable=True, default=default
            )
        )

        assert created.default == default
        inserted = await tables_service.insert_row(table, TableRowInsert(data={}))
        assert inserted["created"] == default
        assert inserted["updated"] == default
        assert inserted["editor"] == default

    @pytest.mark.parametrize("standard_conforming_strings", ["on", "off"])
    @pytest.mark.parametrize(
        ("sql_type", "default"),
        [
            pytest.param(SqlType.TEXT, SPECIAL_TEXT_DEFAULT, id="text"),
            pytest.param(
                SqlType.TEXT, "\\'; SELECT pg_sleep(1); --", id="text-backslash-quote"
            ),
            pytest.param(SqlType.JSONB, SPECIAL_JSON_DEFAULT, id="jsonb"),
        ],
    )
    async def test_rendered_default_is_a_single_literal(
        self,
        tables_service: TablesService,
        standard_conforming_strings: str,
        sql_type: SqlType,
        default: Any,
    ) -> None:
        """Rendered defaults evaluate to the input whatever the string setting is."""
        rendered = handle_default_value(sql_type, default)
        conn = await tables_service.session.connection()
        await conn.exec_driver_sql(
            f"SET LOCAL standard_conforming_strings = {standard_conforming_strings}"
        )
        result = await conn.exec_driver_sql(f"SELECT {rendered}")
        value = result.scalar_one()
        await conn.exec_driver_sql("SET LOCAL standard_conforming_strings = on")
        if sql_type is SqlType.JSONB:
            value = orjson.loads(value) if isinstance(value, str) else value
        assert value == default

    @pytest.mark.parametrize(
        ("sql_type", "default"),
        [
            pytest.param(SqlType.TEXT, "nul\x00byte", id="text-nul"),
            pytest.param(SqlType.JSONB, {"key": "nul\x00byte"}, id="jsonb-nul"),
            pytest.param(SqlType.JSONB, {"nul\x00key": 1}, id="jsonb-nul-key"),
            pytest.param(SqlType.JSONB, {"big": 2**64}, id="jsonb-int-overflow"),
        ],
    )
    async def test_create_column_rejects_defaults_postgres_cannot_store(
        self, tables_service: TablesService, sql_type: SqlType, default: Any
    ) -> None:
        """Defaults Postgres would reject fail validation instead of reaching DDL."""
        table = await tables_service.create_table(
            TableCreate(name="unstorable_default")
        )

        with pytest.raises(ValueError, match="Invalid .* default value"):
            await tables_service.create_column(
                table,
                TableColumnCreate(
                    name="bad", type=sql_type, nullable=True, default=default
                ),
            )

    async def test_update_column_rejects_sql_injection_payload_for_integer_default(
        self, tables_service: TablesService
    ) -> None:
        """Typed defaults should reject SQL-expression payloads instead of rendering them."""
        payload = "1; SELECT pg_sleep(1); --"
        table = await tables_service.create_table(
            TableCreate(name="default_sql_injection_update")
        )
        column = await tables_service.create_column(
            table,
            TableColumnCreate(name="attempts", type=SqlType.INTEGER, nullable=True),
        )

        with pytest.raises(ValueError, match="Invalid integer default value"):
            await tables_service.update_column(
                column,
                TableColumnUpdate(default=payload),
            )

    async def test_get_column_rejects_cross_workspace_lookup(
        self,
        tables_service: TablesService,
        other_tables_service: TablesService,
    ) -> None:
        """Column lookup should fail when table belongs to another workspace."""
        other_table = await other_tables_service.create_table(
            TableCreate(name="other_workspace_table")
        )
        other_column = await other_tables_service.create_column(
            other_table,
            TableColumnCreate(name="external_col", type=SqlType.TEXT),
        )

        with pytest.raises(TracecatNotFoundError):
            await tables_service.get_column(other_table.id, other_column.id)

    async def test_create_single_column_unique_index(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """Test creating a unique index on a single column."""
        # Create the unique index on the 'name' column
        await tables_service.create_unique_index(table, "name")

        # Insert a row with a unique name
        await tables_service.insert_row(
            table, TableRowInsert(data={"name": "UniqueUser", "age": 25})
        )

        # Duplicate user input is a structured conflict.
        with pytest.raises(TableRowError) as exc_info:
            await tables_service.insert_row(
                table, TableRowInsert(data={"name": "UniqueUser", "age": 30})
            )

        # Verify the error message indicates a unique constraint violation
        error_msg = str(exc_info.value)
        assert "unique" in error_msg.lower() or "duplicate" in error_msg.lower()

    @pytest.mark.parametrize("via", ["create_column", "create_table", "update_column"])
    async def test_is_index_creates_unique_index(
        self,
        tables_service: TablesService,
        table: Table,
        session: AsyncSession,
        via: str,
    ) -> None:
        match via:
            case "create_column":
                await tables_service.create_column(
                    table,
                    TableColumnCreate(name="email", type=SqlType.TEXT, is_index=True),
                )
                expected = "email"
            case "create_table":
                table = await tables_service.create_table(
                    TableCreate(
                        name="indexed_on_create",
                        columns=[
                            TableColumnCreate(
                                name="key", type=SqlType.TEXT, is_index=True
                            ),
                            TableColumnCreate(name="value", type=SqlType.TEXT),
                        ],
                    )
                )
                expected = "key"
            case _:
                name_column_id = await session.scalar(
                    select(TableColumn.id).where(
                        TableColumn.table_id == table.id,
                        TableColumn.name == "name",
                    )
                )
                assert name_column_id is not None
                column = await tables_service.get_column(table.id, name_column_id)
                await tables_service.update_column(
                    column, TableColumnUpdate(is_index=True)
                )
                expected = "name"

        refreshed = await tables_service.get_table(table.id)
        assert await tables_service.get_index(refreshed) == [expected]

    async def test_create_table_adds_columns_in_one_statement(
        self,
        tables_service: TablesService,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A new table's columns are added by one ALTER TABLE, not per column."""

        async def fail_create_column(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("create_table must not add columns one by one")

        monkeypatch.setattr(BaseTablesService, "create_column", fail_create_column)
        statements: list[str] = []

        def capture(
            conn: object,
            cursor: object,
            statement: str,
            parameters: object,
            context: object,
            executemany: bool,
        ) -> None:
            statements.append(statement)

        bind = session.get_bind()
        event.listen(bind, "before_cursor_execute", capture)
        try:
            created = await tables_service.create_table(
                TableCreate(
                    name="batched_columns",
                    columns=[
                        TableColumnCreate(name="key", type=SqlType.TEXT, is_index=True),
                        TableColumnCreate(
                            name="count",
                            type=SqlType.INTEGER,
                            nullable=False,
                            default=0,
                        ),
                        TableColumnCreate(
                            name="status",
                            type=SqlType.SELECT,
                            options=["open", "closed"],
                        ),
                    ],
                )
            )
        finally:
            event.remove(bind, "before_cursor_execute", capture)

        add_column_statements = [s for s in statements if "ADD COLUMN" in s]
        assert len(add_column_statements) == 1
        assert add_column_statements[0].count("ADD COLUMN") == 3

        refreshed = await tables_service.get_table(created.id)
        columns = {column.name: column for column in refreshed.columns}
        assert set(columns) == {"key", "count", "status"}
        assert columns["count"].nullable is False
        assert columns["count"].default == "0"
        assert columns["status"].options == ["open", "closed"]
        assert await tables_service.get_index(refreshed) == ["key"]
        await tables_service.insert_row(
            refreshed, TableRowInsert(data={"key": "a", "status": "open"})
        )
        rows = await _list_rows(tables_service, refreshed)
        assert [(row["key"], row["count"], row["status"]) for row in rows] == [
            ("a", 0, "open")
        ]

    async def test_create_unique_index_with_existing_duplicates(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """Test that creating a unique index fails if duplicates already exist."""
        # Insert rows with duplicate names
        await tables_service.insert_row(
            table, TableRowInsert(data={"name": "DuplicateUser", "age": 25})
        )
        await tables_service.insert_row(
            table, TableRowInsert(data={"name": "DuplicateUser", "age": 30})
        )

        # Attempt to create a unique index on 'name' should fail up front with a
        # typed error (surfaced as a 409) rather than a raw database error (500).
        with pytest.raises(ColumnHasDuplicateValuesError) as exc_info:
            await tables_service.create_unique_index(table, "name")

        assert "duplicate values" in str(exc_info.value).lower()

    async def test_create_multiple_unique_index_fails(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """Test that creating multiple unique indexes fails."""
        await tables_service.create_unique_index(table, "name")
        with pytest.raises(ValueError) as exc_info:
            await tables_service.create_unique_index(table, "age")

        assert "Table cannot have multiple unique indexes" in str(exc_info.value)

    @pytest.mark.parametrize("via", ["drop_unique_index", "update_column"])
    async def test_drop_unique_index_removes_index(
        self,
        tables_service: TablesService,
        table: Table,
        session: AsyncSession,
        via: str,
    ) -> None:
        await tables_service.create_unique_index(table, "name")
        assert "name" in await tables_service.get_index(table)

        if via == "drop_unique_index":
            await tables_service.drop_unique_index(table, "name")
        else:
            name_column_id = await session.scalar(
                select(TableColumn.id).where(
                    TableColumn.table_id == table.id,
                    TableColumn.name == "name",
                )
            )
            assert name_column_id is not None
            column = await tables_service.get_column(table.id, name_column_id)
            await tables_service.update_column(
                column, TableColumnUpdate(is_index=False)
            )
        assert await tables_service.get_index(table) == []

    async def test_drop_unique_index_fails_when_no_index(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """Test that dropping a unique index fails when none exists on the column."""
        with pytest.raises(ValueError) as exc_info:
            await tables_service.drop_unique_index(table, "name")

        assert "No unique index exists on column 'name'" in str(exc_info.value)


@pytest.mark.anyio
class TestTableRows:
    async def test_insert_and_get_row(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """Test inserting a new row and then retrieving it."""
        # Insert a row using TableRowInsert
        row_insert = TableRowInsert(data={"name": "John", "age": 30})
        inserted = await tables_service.insert_row(table, row_insert)
        assert inserted is not None, "Inserted row should not be None"

        # Extract row_id from the returned object whether it's a dict or an object
        row_id: UUID = inserted["id"]

        # Retrieve the row using get_row
        retrieved = await tables_service.get_row(table, row_id)

        # Verify the inserted data
        logger.info("Retrieved row", retrieved=retrieved)
        assert retrieved["name"] == "John"
        assert retrieved["age"] == 30
        assert "created_at" in retrieved
        assert "updated_at" in retrieved

    async def test_row_payloads_hide_internal_tenant_column(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """Row payloads should hide internal tenant columns."""
        inserted = await tables_service.insert_row(
            table, TableRowInsert(data={"name": "Hidden", "age": 33})
        )

        assert DYNAMIC_WORKSPACE_TENANT_COLUMN not in inserted

        retrieved = await tables_service.get_row(table, inserted["id"])
        assert DYNAMIC_WORKSPACE_TENANT_COLUMN not in retrieved

        rows = await _list_rows(tables_service, table)
        assert all(DYNAMIC_WORKSPACE_TENANT_COLUMN not in row for row in rows)

        conn = await tables_service.session.connection()
        physical_row = (
            await conn.execute(
                sa.text(
                    f'''
                    SELECT "{DYNAMIC_WORKSPACE_TENANT_COLUMN}"
                    FROM "{tables_service._get_schema_name()}"."{table.name}"
                    WHERE id = :row_id
                    '''
                ),
                {"row_id": inserted["id"]},
            )
        ).one()
        assert physical_row[0] == tables_service.workspace_id

    async def test_upsert_single_column_unique_index(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """Test upserting with a single column unique index."""
        # Insert initial row
        row_insert = TableRowInsert(data={"name": "John", "age": 30})
        inserted = await tables_service.insert_row(table, row_insert)
        assert inserted is not None, "Inserted row should not be None"

        # Create unique index on name column
        await tables_service.create_unique_index(table, "name")

        # Upsert using name as unique index
        upsert_data = {"name": "John", "age": 35}
        upsert_insert = TableRowInsert(data=upsert_data, upsert=True)
        upserted = await tables_service.insert_row(table, upsert_insert)

        # Verify row was updated
        assert upserted["name"] == "John"
        assert upserted["age"] == 35

        # Verify only one row exists
        rows = await _list_rows(tables_service, table)
        assert len(rows) == 1, "Only one row should exist after upsert"

        assert "updated_at" in upserted
        assert isinstance(upserted["updated_at"], datetime)

    @pytest.mark.parametrize(
        ("batch", "create_index", "row", "error"),
        [
            pytest.param(
                False,
                False,
                {"name": "TestUser", "age": 41},
                "Table must have at least one unique index for upsert",
                id="single-no-index",
            ),
            pytest.param(
                False,
                True,
                {"age": 41},
                "Data to upsert must contain the unique index column",
                id="single-missing-index-column",
            ),
            pytest.param(
                True,
                False,
                {"name": "Alice", "age": 26},
                "Table must have at least one unique index for upsert",
                id="batch-no-index",
            ),
            pytest.param(
                True,
                True,
                {"age": 25},
                "Each row to upsert must contain the unique index column",
                id="batch-missing-index-column",
            ),
        ],
    )
    async def test_upsert_requires_unique_index_column(
        self,
        tables_service: TablesService,
        table: Table,
        batch: bool,
        create_index: bool,
        row: dict[str, Any],
        error: str,
    ) -> None:
        if create_index:
            await tables_service.create_unique_index(table, "name")
        with pytest.raises(ValueError, match=error):
            if batch:
                await tables_service.batch_insert_rows(table, [row], upsert=True)
            else:
                await tables_service.insert_row(
                    table, TableRowInsert(data=row, upsert=True)
                )

    async def test_update_row(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """Test updating an existing row and verifying the data changed."""

        # Insert a row
        row_insert = TableRowInsert(data={"name": "Alice", "age": 25})
        inserted = await tables_service.insert_row(table, row_insert)
        assert inserted is not None, "Inserted row should not be None"

        row_id: UUID = inserted["id"]

        # Update the row: change age from 25 to 26
        updated = await tables_service.update_row(table, row_id, {"age": 26})
        assert updated is not None, "Updated row should not be None"

        # Verify the update
        assert updated["age"] == 26
        assert updated["name"] == "Alice"  # Name should remain unchanged
        assert "updated_at" in updated
        assert isinstance(updated["updated_at"], datetime)

    async def test_row_writes_bump_updated_at(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """Upserts and updates must advance updated_at past its insert time."""
        await tables_service.create_unique_index(table, "name")
        rows = {
            name: await tables_service.insert_row(
                table, TableRowInsert(data={"name": name, "age": 1})
            )
            for name in ("single", "batch")
        }

        async def updated_at(name: str) -> datetime:
            listed = await _list_rows(tables_service, table)
            return next(row for row in listed if row["name"] == name)["updated_at"]

        writes = [
            (
                "single",
                lambda: tables_service.insert_row(
                    table,
                    TableRowInsert(data={"name": "single", "age": 2}, upsert=True),
                ),
            ),
            (
                "single",
                lambda: tables_service.update_row(
                    table, rows["single"]["id"], {"age": 3}
                ),
            ),
            (
                "batch",
                lambda: tables_service.batch_insert_rows(
                    table, [{"name": "batch", "age": 2}], upsert=True
                ),
            ),
            (
                "batch",
                lambda: tables_service.batch_update_rows(
                    table, [rows["batch"]["id"]], {"age": 3}
                ),
            ),
        ]
        for name, write in writes:
            before = await updated_at(name)
            await write()
            assert await updated_at(name) > before

    async def test_insert_row_preserves_null_for_text_column(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """Inserting None into a TEXT column should store SQL NULL, not "None"."""
        inserted = await tables_service.insert_row(
            table, TableRowInsert(data={"name": None, "age": 30})
        )
        assert inserted["name"] is None

        retrieved = await tables_service.get_row(table, inserted["id"])
        assert retrieved["name"] is None

    async def test_update_row_preserves_null_for_text_column(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """Updating a TEXT column to None should store SQL NULL, not "None"."""
        inserted = await tables_service.insert_row(
            table, TableRowInsert(data={"name": "Alice", "age": 25})
        )
        row_id: UUID = inserted["id"]

        updated = await tables_service.update_row(table, row_id, {"name": None})
        assert updated["name"] is None

        retrieved = await tables_service.get_row(table, row_id)
        assert retrieved["name"] is None

    async def test_insert_row_and_batch_insert_rows_agree_on_null_text(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """insert_row and batch_insert_rows must store the same value for a
        None TEXT column. Before the fix, insert_row stored the string "None"
        while batch_insert_rows stored real SQL NULL for the same input.
        """
        single = await tables_service.insert_row(
            table, TableRowInsert(data={"name": None, "age": 30})
        )
        await tables_service.batch_insert_rows(table, [{"name": None, "age": 31}])

        rows = await _list_rows(tables_service, table)
        batch_row = next(r for r in rows if r["id"] != single["id"])

        assert single["name"] is None
        assert batch_row["name"] is None

    async def test_delete_row(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """Test deleting a row and verifying it no longer exists."""
        # Insert a row
        row_insert = TableRowInsert(data={"name": "Bob", "age": 40})
        inserted = await tables_service.insert_row(table, row_insert)
        assert inserted is not None, "Inserted row should not be None"

        row_id: UUID = inserted["id"]

        # Delete the row
        await tables_service.delete_row(table, row_id)

        # Attempt to retrieve the deleted row; should raise TracecatNotFoundError
        with pytest.raises(TracecatNotFoundError):
            await tables_service.get_row(table, row_id)

    async def test_lookup_row(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """Test the lookup_row method to filter rows by column values."""
        # Insert multiple rows
        await tables_service.insert_row(
            table, TableRowInsert(data={"name": "Bob", "age": 40})
        )
        await tables_service.insert_row(
            table, TableRowInsert(data={"name": "Carol", "age": 35})
        )
        await tables_service.insert_row(
            table, TableRowInsert(data={"name": "Bob", "age": 45})
        )

        # Lookup rows where name is 'Bob' and age is 40
        results = await tables_service.lookup_rows(
            table_name=table.name, columns=["name", "age"], values=["Bob", 40]
        )

        # Verify that only one row matches
        assert len(results) == 1
        result = results[0]
        assert result["name"] == "Bob"
        assert result["age"] == 40

    async def test_lookup_row_rejects_invalid_column_alias(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """Invalid external column names should not alias to a different column."""
        with pytest.raises(ValueError, match="Identifier must"):
            await tables_service.lookup_rows(
                table_name=table.name,
                columns=["na-me"],
                values=["Bob"],
            )

    async def test_lookup_row_allows_system_id_column(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """System columns should remain available to lookup_rows."""
        inserted = await tables_service.insert_row(
            table, TableRowInsert(data={"name": "Bob", "age": 40})
        )

        results = await tables_service.lookup_rows(
            table_name=table.name,
            columns=["id"],
            values=[inserted["id"]],
        )

        assert len(results) == 1
        assert results[0]["id"] == inserted["id"]

    async def test_exists_rows_allows_system_id_column(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """System columns should remain available to exists_rows."""
        inserted = await tables_service.insert_row(
            table, TableRowInsert(data={"name": "Bob", "age": 40})
        )

        exists = await tables_service.exists_rows(
            table_name=table.name,
            columns=["id"],
            values=[inserted["id"]],
        )

        assert exists is True

    async def test_lookup_row_by_id_string(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """JSON callers pass ids as strings; they must bind as uuid, not varchar."""
        inserted = await tables_service.insert_row(
            table, TableRowInsert(data={"name": "Bob", "age": 40})
        )

        results = await tables_service.lookup_rows(
            table_name=table.name,
            columns=["id"],
            values=[str(inserted["id"])],
        )
        assert len(results) == 1
        assert results[0]["id"] == inserted["id"]

        exists = await tables_service.exists_rows(
            table_name=table.name,
            columns=["id"],
            values=[str(inserted["id"])],
        )
        assert exists is True

    async def test_lookup_row_by_id_rejects_non_uuid(
        self, tables_service: TablesService, table: Table
    ) -> None:
        with pytest.raises(ValueError, match="expects a UUID"):
            await tables_service.lookup_rows(
                table_name=table.name, columns=["id"], values=["not-a-uuid"]
            )

    @pytest.mark.parametrize("column", ["created_at", "updated_at"])
    async def test_lookup_row_rejects_invalid_timestamp(
        self, tables_service: TablesService, table: Table, column: str
    ) -> None:
        with pytest.raises(ValueError, match="Invalid ISO datetime"):
            await tables_service.lookup_rows(
                table_name=table.name, columns=[column], values=["not-a-date"]
            )
        with pytest.raises(ValueError, match="Invalid ISO datetime"):
            await tables_service.exists_rows(
                table_name=table.name, columns=[column], values=["not-a-date"]
            )

    async def test_lookup_row_coerces_string_to_integer_column(
        self, tables_service: TablesService, table: Table
    ) -> None:
        await tables_service.insert_row(
            table, TableRowInsert(data={"name": "Bob", "age": 40})
        )

        results = await tables_service.lookup_rows(
            table_name=table.name, columns=["age"], values=["40"]
        )
        assert len(results) == 1
        assert results[0]["age"] == 40

    async def test_list_rows(self, tables_service: TablesService, table: Table) -> None:
        """Test listing rows with cursor-based pagination."""
        # Insert multiple test rows
        test_data = [
            {"name": "Alice", "age": 25},
            {"name": "Bob", "age": 30},
            {"name": "Carol", "age": 35},
            {"name": "David", "age": 40},
            {"name": "Eve", "age": 45},
        ]

        for data in test_data:
            await tables_service.insert_row(table, TableRowInsert(data=data))

        # Test default pagination
        all_rows = await _list_rows(tables_service, table)
        assert len(all_rows) == 5

        # Test first page
        first_page = await _list_rows_page(tables_service, table, limit=2)
        assert len(first_page.items) == 2
        assert [row["id"] for row in first_page.items] == [
            row["id"] for row in all_rows[:2]
        ]
        assert first_page.has_more is True
        assert first_page.next_cursor is not None

        # Test second page using cursor
        second_page = await _list_rows_page(
            tables_service,
            table,
            limit=2,
            cursor=first_page.next_cursor,
        )
        assert len(second_page.items) == 2
        assert [row["id"] for row in second_page.items] == [
            row["id"] for row in all_rows[2:4]
        ]
        assert second_page.has_more is True
        assert second_page.next_cursor is not None

        # Final page should contain the remainder and no next cursor
        final_page = await _list_rows_page(
            tables_service,
            table,
            limit=2,
            cursor=second_page.next_cursor,
        )
        assert len(final_page.items) == 1
        assert [row["id"] for row in final_page.items] == [
            row["id"] for row in all_rows[4:5]
        ]
        assert final_page.has_more is False
        assert final_page.next_cursor is None

    async def test_search_rows_multi_select_cursor_round_trip(
        self,
        tables_service: TablesService,
    ) -> None:
        table = await tables_service.create_table(
            TableCreate(
                name="multi_select_cursor_table",
                columns=[
                    TableColumnCreate(
                        name="tags",
                        type=SqlType.MULTI_SELECT,
                        options=["alpha", "beta", "gamma"],
                    )
                ],
            )
        )
        for tags in (["gamma"], ["alpha"], ["beta"]):
            await tables_service.insert_row(
                table,
                TableRowInsert(data={"tags": tags}),
            )

        all_rows = await tables_service.search_rows(
            table,
            limit=3,
            order_by="tags",
            sort="asc",
        )
        first = await tables_service.search_rows(
            table,
            limit=1,
            order_by="tags",
            sort="asc",
        )
        assert first.next_cursor is not None
        second = await tables_service.search_rows(
            table,
            limit=1,
            cursor=first.next_cursor,
            order_by="tags",
            sort="asc",
        )

        assert [row["id"] for row in first.items + second.items] == [
            row["id"] for row in all_rows.items[:2]
        ]

    async def test_list_rows_reverse_pagination_flags(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """Reverse pagination flags should match the returned page direction."""
        # Insert enough rows to paginate
        for i in range(5):
            await tables_service.insert_row(
                table, TableRowInsert(data={"name": f"User{i}", "age": 20 + i})
            )

        all_rows = await _list_rows(tables_service, table)
        first_page = await _list_rows_page(tables_service, table, limit=2)
        second_page = await _list_rows_page(
            tables_service,
            table,
            limit=2,
            cursor=first_page.next_cursor,
        )
        assert second_page.prev_cursor is not None

        # Direction is encoded in the previous-page cursor. ``reverse`` remains
        # accepted by the service for API compatibility.
        reverse_page = await _list_rows_page(
            tables_service,
            table,
            limit=2,
            cursor=second_page.prev_cursor,
            reverse=True,
        )

        assert [row["id"] for row in reverse_page.items] == [
            row["id"] for row in all_rows[:2]
        ]

        # In response direction:
        # - has_more: there is a forward page available (cursor origin and newer items)
        # - has_previous: there are no older rows before this reverse page
        assert reverse_page.has_more is True
        assert reverse_page.has_previous is False

    async def test_list_rows_reverse_pagination_returns_adjacent_page(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """A previous cursor returns the adjacent page, not the first page."""
        for i in range(7):
            await tables_service.insert_row(
                table,
                TableRowInsert(data={"name": f"User{i}", "age": i}),
            )

        all_rows = await _list_rows(tables_service, table)
        expected_ids = [row["id"] for row in all_rows]

        page1 = await _list_rows_page(tables_service, table, limit=2)
        page2 = await _list_rows_page(
            tables_service,
            table,
            limit=2,
            cursor=page1.next_cursor,
        )
        page3 = await _list_rows_page(
            tables_service,
            table,
            limit=2,
            cursor=page2.next_cursor,
        )
        assert [row["id"] for row in page3.items] == expected_ids[4:6]
        assert page3.prev_cursor is not None

        back = await _list_rows_page(
            tables_service,
            table,
            limit=2,
            cursor=page3.prev_cursor,
            reverse=True,
        )
        assert [row["id"] for row in back.items] == expected_ids[2:4]
        assert back.next_cursor is not None
        assert back.prev_cursor is not None

        forward_again = await _list_rows_page(
            tables_service,
            table,
            limit=2,
            cursor=back.next_cursor,
        )
        assert [row["id"] for row in forward_again.items] == expected_ids[4:6]

        back_to_first = await _list_rows_page(
            tables_service,
            table,
            limit=2,
            cursor=back.prev_cursor,
            reverse=True,
        )
        assert [row["id"] for row in back_to_first.items] == expected_ids[:2]
        assert back_to_first.next_cursor is not None
        assert back_to_first.prev_cursor is None

    async def test_table_editor_list_rows_reverse_pagination_flags(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """TableEditorService reverse pagination should expose forward-facing flags."""
        editor = TableEditorService(
            tables_service.session,
            tables_service.role,
            table_name=table.name,
            schema_name=tables_service._get_schema_name(),
        )

        for i in range(5):
            await editor.insert_row(
                TableRowInsert(data={"name": f"Editor{i}", "age": i})
            )

        first_page = await editor.list_rows(limit=2)
        assert first_page.next_cursor is not None

        reverse_page = await editor.list_rows(
            limit=2, cursor=first_page.next_cursor, reverse=True
        )

        assert len(reverse_page.items) == 1
        assert reverse_page.has_more is True
        assert reverse_page.has_previous is False
        assert reverse_page.next_cursor is not None
        assert reverse_page.prev_cursor is None

    async def test_table_editor_row_payloads_hide_internal_tenant_column(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """Editor row payloads should hide internal tenant columns."""
        editor = TableEditorService(
            tables_service.session,
            tables_service.role,
            table_name=table.name,
            schema_name=tables_service._get_schema_name(),
        )

        inserted = await editor.insert_row(
            TableRowInsert(data={"name": "Editor hidden", "age": 33})
        )
        assert DYNAMIC_WORKSPACE_TENANT_COLUMN not in inserted

        retrieved = await editor.get_row(inserted["id"])
        assert DYNAMIC_WORKSPACE_TENANT_COLUMN not in retrieved

        page = await editor.list_rows(limit=10)
        assert all(DYNAMIC_WORKSPACE_TENANT_COLUMN not in row for row in page.items)

    async def test_table_editor_get_columns_hides_internal_tenant_column(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """Editor column listings should hide internal tenant columns."""
        editor = TableEditorService(
            tables_service.session,
            tables_service.role,
            table_name=table.name,
            schema_name=tables_service._get_schema_name(),
        )

        columns = await editor.get_columns()

        assert DYNAMIC_WORKSPACE_TENANT_COLUMN not in {
            column["name"] for column in columns
        }

        conn = await tables_service.session.connection()
        physical_columns = await conn.run_sync(
            lambda sync_conn: sa.inspect(sync_conn).get_columns(
                table.name, schema=tables_service._get_schema_name()
            )
        )
        assert DYNAMIC_WORKSPACE_TENANT_COLUMN in {
            column["name"] for column in physical_columns
        }

    async def test_table_editor_visible_columns_refresh_after_create_column(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """Editor visible-column cache should refresh after schema changes."""
        editor = TableEditorService(
            tables_service.session,
            tables_service.role,
            table_name=table.name,
            schema_name=tables_service._get_schema_name(),
        )

        await editor.list_rows(limit=1)
        await editor.create_column(TableColumnCreate(name="city", type=SqlType.TEXT))

        inserted = await editor.insert_row(
            TableRowInsert(data={"name": "Editor city", "age": 4, "city": "NYC"})
        )
        assert inserted["city"] == "NYC"

        retrieved = await editor.get_row(inserted["id"])
        assert retrieved["city"] == "NYC"

    async def test_visible_column_names_preserves_legacy_underscore_names(self) -> None:
        """Visibility filtering should not reject legacy underscore-prefixed names."""
        assert visible_column_names(["_legacy_field", "__tc_workspace_id"]) == [
            "id",
            "created_at",
            "updated_at",
            "_legacy_field",
        ]

    async def test_table_editor_insert_row_rejects_internal_column(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """Editor inserts should reject internal/system-managed columns."""
        editor = TableEditorService(
            tables_service.session,
            tables_service.role,
            table_name=table.name,
            schema_name=tables_service._get_schema_name(),
        )

        with pytest.raises(ValueError, match="reserved for internal use"):
            await editor.insert_row(
                TableRowInsert(
                    data={
                        DYNAMIC_WORKSPACE_TENANT_COLUMN: str(
                            tables_service.workspace_id
                        )
                    }
                )
            )

        with pytest.raises(ValueError, match="reserved for internal use"):
            await editor.insert_row(
                TableRowInsert(
                    data={"__TC_workspace_id": str(tables_service.workspace_id)}
                )
            )

    async def test_table_editor_update_row_rejects_internal_column(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """Editor updates should reject internal/system-managed columns."""
        editor = TableEditorService(
            tables_service.session,
            tables_service.role,
            table_name=table.name,
            schema_name=tables_service._get_schema_name(),
        )
        inserted = await editor.insert_row(
            TableRowInsert(data={"name": "Editor", "age": 1})
        )

        with pytest.raises(ValueError, match="reserved for internal use"):
            await editor.update_row(
                inserted["id"],
                {DYNAMIC_WORKSPACE_TENANT_COLUMN: str(tables_service.workspace_id)},
            )

    async def test_table_editor_delete_column_rejects_internal_column(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """Editor column deletion should reject internal/system-managed columns."""
        editor = TableEditorService(
            tables_service.session,
            tables_service.role,
            table_name=table.name,
            schema_name=tables_service._get_schema_name(),
        )

        with pytest.raises(ValueError, match="reserved for internal use"):
            await editor.delete_column(DYNAMIC_WORKSPACE_TENANT_COLUMN)

    async def test_batch_insert_rows(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """Test batch inserting multiple rows."""

        # Test data
        rows = [
            {"name": "Alice", "age": 25},
            {"name": "Bob", "age": 30},
            {"name": "Carol", "age": 35},
        ]

        # Insert batch
        inserted_count = await tables_service.batch_insert_rows(table, rows)
        assert inserted_count == 3

        # Verify all rows were inserted
        all_rows = await _list_rows(tables_service, table)
        assert len(all_rows) == 3
        names = {row["name"] for row in all_rows}
        assert names == {"Alice", "Bob", "Carol"}

    async def test_batch_insert_exceeding_chunk_size(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """Test batch insert fails when exceeding chunk size."""
        # Create more rows than the chunk size
        rows = [
            {"name": f"Person{i}", "age": i}
            for i in range(1001)  # Default chunk size is 1000
        ]

        # Should raise ValueError
        with pytest.raises(ValueError) as exc_info:
            await tables_service.batch_insert_rows(table, rows)
        assert "exceeds maximum" in str(exc_info.value)

    async def test_batch_insert_rollback_on_error(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """Test that no rows are inserted if there's an error with any row."""
        # Mix of valid and invalid data (invalid type for age)
        rows = [
            {"name": "Alice", "age": 25},
            {"name": "Bob", "age": "invalid"},  # This should cause an error
            {"name": "Carol", "age": 35},
        ]

        # Input coercion now fails before SQL execution, but the batch should
        # still behave atomically and leave the table unchanged.
        with pytest.raises(TableRowError, match="requires a valid INTEGER value"):
            await tables_service.batch_insert_rows(table, rows)

        # Verify no rows were inserted (transaction rolled back)
        all_rows = await _list_rows(tables_service, table)
        assert len(all_rows) == 0

    async def test_batch_insert_rows_with_upsert(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """Test batch inserting with upsert functionality."""
        # Create unique index on name column first
        await tables_service.create_unique_index(table, "name")

        # Initial batch insert
        initial_rows = [
            {"name": "Alice", "age": 25},
            {"name": "Bob", "age": 30},
            {"name": "Carol", "age": 35},
        ]
        inserted_count = await tables_service.batch_insert_rows(table, initial_rows)
        assert inserted_count == 3

        # Verify initial insert
        all_rows = await _list_rows(tables_service, table)
        assert len(all_rows) == 3

        # Batch upsert with some existing and some new rows
        upsert_rows = [
            {"name": "Alice", "age": 26},  # Update existing
            {"name": "Bob", "age": 31},  # Update existing
            {"name": "David", "age": 40},  # Insert new
            {"name": "Eve", "age": 45},  # Insert new
        ]
        upserted_count = await tables_service.batch_insert_rows(
            table, upsert_rows, upsert=True
        )
        assert upserted_count == 4  # 2 updates + 2 inserts

        # Verify final state
        final_rows = await _list_rows(tables_service, table)
        assert len(final_rows) == 5  # 3 original + 2 new

        # Check updated values
        name_to_age = {row["name"]: row["age"] for row in final_rows}
        assert name_to_age["Alice"] == 26  # Updated
        assert name_to_age["Bob"] == 31  # Updated
        assert name_to_age["Carol"] == 35  # Unchanged
        assert name_to_age["David"] == 40  # New
        assert name_to_age["Eve"] == 45  # New

    async def test_batch_upsert_no_null_overwrite(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """Test that batch upsert doesn't overwrite columns with NULL when rows have different columns."""
        # Create unique index on name column
        await tables_service.create_unique_index(table, "name")

        # Insert initial row with both name and age
        initial_row = {"name": "Alice", "age": 25}
        await tables_service.insert_row(table, TableRowInsert(data=initial_row))

        # Verify initial state
        rows = await _list_rows(tables_service, table)
        assert len(rows) == 1
        assert rows[0]["name"] == "Alice"
        assert rows[0]["age"] == 25

        # Batch upsert with rows having different columns
        # First row has only name (missing age)
        # Second row has both name and age
        upsert_rows = [
            {"name": "Alice"},  # Missing age column - should NOT nullify existing age
            {"name": "Bob", "age": 30},  # New row with both columns
        ]

        await tables_service.batch_insert_rows(table, upsert_rows, upsert=True)

        # Verify that Alice's age was NOT overwritten with NULL
        final_rows = await _list_rows(tables_service, table)
        assert len(final_rows) == 2

        alice_row = next(row for row in final_rows if row["name"] == "Alice")
        bob_row = next(row for row in final_rows if row["name"] == "Bob")

        # Alice's age should remain unchanged (not NULL)
        assert alice_row["age"] == 25
        # Bob should have the specified age
        assert bob_row["age"] == 30

    async def test_batch_upsert_with_mixed_operations(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """Test batch upsert with a mix of inserts and updates in a single batch."""
        # Create unique index on name column
        await tables_service.create_unique_index(table, "name")

        # Insert initial data
        initial_rows = [
            {"name": "Alice", "age": 25},
            {"name": "Bob", "age": 30},
        ]
        await tables_service.batch_insert_rows(table, initial_rows)

        # Batch upsert with mixed operations
        mixed_rows = [
            {"name": "Alice", "age": 26},  # Update
            {"name": "Carol", "age": 35},  # Insert
            {"name": "Bob", "age": 31},  # Update
            {"name": "David", "age": 40},  # Insert
            {"name": "Eve", "age": 45},  # Insert
        ]

        count = await tables_service.batch_insert_rows(table, mixed_rows, upsert=True)
        assert count == 5  # 2 updates + 3 inserts

        # Verify final state
        final_rows = await _list_rows(tables_service, table)
        assert len(final_rows) == 5

        # Check all values
        name_to_age = {row["name"]: row["age"] for row in final_rows}
        assert name_to_age == {
            "Alice": 26,
            "Bob": 31,
            "Carol": 35,
            "David": 40,
            "Eve": 45,
        }

    async def test_lookup_row_multiple(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """Test lookup_row returns multiple rows when more than one matching row exists."""
        # Insert two rows with the same data for lookup
        await tables_service.insert_row(
            table, TableRowInsert(data={"name": "Charlie", "age": 50})
        )
        await tables_service.insert_row(
            table, TableRowInsert(data={"name": "Charlie", "age": 60})
        )
        await tables_service.insert_row(
            table, TableRowInsert(data={"name": "Charlie", "age": 70})
        )

        # Lookup rows where name is 'Charlie' and age is 50
        results = await tables_service.lookup_rows(
            table_name=table.name, columns=["name"], values=["Charlie"]
        )

        # Assert that we get more than one result
        assert len(results) == 3, "Expected multiple rows to be returned by lookup_row"
        assert results[0]["name"] == "Charlie"
        assert results[0]["age"] == 50
        assert results[1]["name"] == "Charlie"
        assert results[1]["age"] == 60
        assert results[2]["name"] == "Charlie"
        assert results[2]["age"] == 70

        # Now limit the results to 2
        results = await tables_service.lookup_rows(
            table_name=table.name, columns=["name"], values=["Charlie"], limit=2
        )
        assert len(results) == 2
        assert results[0]["name"] == "Charlie"
        assert results[0]["age"] == 50

        assert results[1]["name"] == "Charlie"
        assert results[1]["age"] == 60

    async def test_lookup_rows_page_paginates_all_matches(
        self, tables_service: TablesService, table: Table
    ) -> None:
        """lookup_rows_page traverses all matching rows via next_cursor."""
        for age in (50, 60, 70):
            await tables_service.insert_row(
                table, TableRowInsert(data={"name": "Charlie", "age": age})
            )
        await tables_service.insert_row(
            table, TableRowInsert(data={"name": "Other", "age": 99})
        )

        page1 = await tables_service.lookup_rows_page(
            table_name=table.name, columns=["name"], values=["Charlie"], limit=2
        )
        assert len(page1.items) == 2
        assert page1.has_more is True
        assert page1.next_cursor is not None

        page2 = await tables_service.lookup_rows_page(
            table_name=table.name,
            columns=["name"],
            values=["Charlie"],
            limit=2,
            cursor=page1.next_cursor,
        )
        assert len(page2.items) == 1
        assert page2.has_more is False
        assert page2.next_cursor is None
        seen_ages = [row["age"] for row in page1.items + page2.items]
        assert sorted(seen_ages) == [50, 60, 70]


@pytest.mark.anyio
class TestTableDataTypes:
    """Test suite for verifying all supported SQL data types."""

    @pytest.fixture
    async def complex_table(self, tables_service: TablesService) -> Table:
        """Create a table with columns for all supported SQL types."""
        table = await tables_service.create_table(TableCreate(name="type_test_table"))

        # Create columns for each SQL type
        columns = [
            TableColumnCreate(name="text_col", type=SqlType.TEXT),
            TableColumnCreate(name="int_col", type=SqlType.INTEGER),
            TableColumnCreate(name="numeric_col", type=SqlType.NUMERIC),
            TableColumnCreate(name="bool_col", type=SqlType.BOOLEAN),
            TableColumnCreate(name="json_col", type=SqlType.JSONB),
            TableColumnCreate(name="timestamptz_col", type=SqlType.TIMESTAMPTZ),
        ]

        for column in columns:
            await tables_service.create_column(table, column)

        await tables_service.session.refresh(table)
        return table

    async def test_insert_all_types(
        self, tables_service: TablesService, complex_table: Table
    ) -> None:
        """Test inserting and retrieving values of all supported SQL types."""
        naive_timestamp = datetime(2024, 2, 24, 12, 0)
        expected_timestamp = naive_timestamp.replace(tzinfo=UTC)
        test_json = {"key": "value", "nested": {"list": [1, 2, 3]}}

        # Create test data covering all types
        test_data = {
            "text_col": "Hello, World!",
            "int_col": 42,
            "numeric_col": Decimal("3.14159"),
            "bool_col": True,
            "json_col": test_json,
            "timestamptz_col": naive_timestamp,
        }

        # Insert the test data
        row_insert = TableRowInsert(data=test_data)
        inserted = await tables_service.insert_row(complex_table, row_insert)
        assert inserted is not None, "Inserted row should not be None"

        # Retrieve the row
        row_id = inserted["id"]
        retrieved = await tables_service.get_row(complex_table, row_id)

        # Verify each column type and value
        assert retrieved["text_col"] == "Hello, World!"
        assert retrieved["int_col"] == 42
        assert retrieved["numeric_col"] == Decimal("3.14159")
        assert retrieved["bool_col"] is True
        assert retrieved["json_col"] == test_json

        # DateTime comparisons
        retrieved_timestamptz = retrieved["timestamptz_col"]
        assert isinstance(retrieved_timestamptz, datetime)
        assert retrieved_timestamptz == expected_timestamp
        assert retrieved_timestamptz.tzinfo == UTC

    async def test_numeric_string_preserves_scale(
        self, tables_service: TablesService, complex_table: Table
    ) -> None:
        """String inputs for NUMERIC columns should round-trip as exact Decimal values."""
        inserted = await tables_service.insert_row(
            complex_table, TableRowInsert(data={"numeric_col": "1.30"})
        )

        assert inserted["numeric_col"] == Decimal("1.30")

        row_id = inserted["id"]
        updated = await tables_service.update_row(
            complex_table, row_id, {"numeric_col": "1.230"}
        )

        assert updated["numeric_col"] == Decimal("1.230")

    async def test_timestamptz_normalisation(
        self, tables_service: TablesService, complex_table: Table
    ) -> None:
        """Ensure TIMESTAMPTZ values are normalised to UTC on insert and update."""
        naive_value = datetime(2024, 3, 1, 10, 30)
        inserted = await tables_service.insert_row(
            complex_table, TableRowInsert(data={"timestamptz_col": naive_value})
        )

        expected_insert_value = naive_value.replace(tzinfo=UTC)
        assert inserted["timestamptz_col"] == expected_insert_value

        row_id = inserted["id"]
        offset_zone = timezone(timedelta(hours=-5))
        aware_value = datetime(2024, 3, 1, 5, 30, tzinfo=offset_zone)
        updated = await tables_service.update_row(
            complex_table, row_id, {"timestamptz_col": aware_value}
        )
        expected_update_value = aware_value.astimezone(UTC)
        assert updated["timestamptz_col"] == expected_update_value

        batch_rows = [
            {"timestamptz_col": datetime(2024, 3, 2, 9, 0)},
            {
                "timestamptz_col": datetime(
                    2024, 3, 2, 6, 0, tzinfo=timezone(timedelta(hours=-3))
                )
            },
        ]
        affected = await tables_service.batch_insert_rows(complex_table, batch_rows)
        assert affected == 2

        rows = await _list_rows(tables_service, complex_table)
        # Extract non-null TIMESTAMPTZ values for verification
        extracted = [row["timestamptz_col"] for row in rows if row["timestamptz_col"]]
        assert len(extracted) == 3
        assert all(value.tzinfo == UTC for value in extracted)

        expected_values = sorted(
            [
                expected_update_value,
                datetime(2024, 3, 2, 9, 0, tzinfo=UTC),
                datetime(2024, 3, 2, 9, 0, tzinfo=UTC),
            ]
        )
        assert sorted(extracted) == expected_values

    async def test_date_coercion_on_insert_and_update(
        self, tables_service: TablesService
    ) -> None:
        """Ensure DATE values are coerced before binding to the database."""
        table = await tables_service.create_table(TableCreate(name="date_type_table"))
        await tables_service.create_column(
            table, TableColumnCreate(name="date_col", type=SqlType.DATE)
        )

        inserted = await tables_service.insert_row(
            table, TableRowInsert(data={"date_col": "2026-02-06"})
        )
        assert inserted["date_col"] == date(2026, 2, 6)

        updated = await tables_service.update_row(
            table,
            inserted["id"],
            {"date_col": datetime(2026, 2, 7, 12, 30)},
        )
        assert updated["date_col"] == date(2026, 2, 7)

    @pytest.mark.usefixtures("db")
    @pytest.mark.parametrize(
        "invalid_data,expected_error",
        [
            # Test invalid integer
            pytest.param(
                {"int_col": "not a number"},
                "Column 'int_col' requires a valid INTEGER value.",
                id="invalid_integer",
            ),
            # Test invalid boolean
            pytest.param(
                {"bool_col": "not a boolean"},
                "Column 'bool_col' requires a valid BOOLEAN value.",
                id="invalid_boolean",
            ),
            # Test invalid JSON input
            pytest.param(
                {"json_col": object()},
                "Column 'json_col' requires a valid JSONB value.",
                id="invalid_json",
            ),
            # Test invalid timestamp
            pytest.param(
                {"timestamptz_col": "not-a-timestamp"},
                "Column 'timestamptz_col' requires a valid TIMESTAMPTZ value.",
                id="invalid_timestamp",
            ),
        ],
        scope="function",
    )
    async def test_invalid_type_conversions(
        self,
        tables_service: TablesService,
        complex_table: Table,
        invalid_data: dict,
        expected_error: str,
    ) -> None:
        """Test that invalid type conversions are handled appropriately."""
        with pytest.raises(TableRowError) as exc_info:
            await tables_service.insert_row(
                complex_table, TableRowInsert(data=invalid_data)
            )
        assert expected_error in str(exc_info.value)

    async def test_edge_cases(
        self, tables_service: TablesService, complex_table: Table
    ) -> None:
        """Test edge cases for each data type."""
        edge_cases = {
            "text_col": "",  # Empty string
            "int_col": 0,  # Zero
            "numeric_col": Decimal("0.0"),  # Zero decimal
            "bool_col": False,  # False boolean
            "json_col": {},  # Empty JSON
            "timestamptz_col": datetime(
                2025, 3, 15, 12, 0, 0, 0, tzinfo=UTC
            ),  # Arbitrary future datetime
        }

        # Insert edge cases
        row_insert = TableRowInsert(data=edge_cases)
        inserted = await tables_service.insert_row(complex_table, row_insert)
        assert inserted is not None, "Inserted row should not be None"

        # Retrieve and verify
        row_id = inserted["id"]
        retrieved = await tables_service.get_row(complex_table, row_id)

        # Verify each edge case
        assert retrieved["text_col"] == ""
        assert retrieved["int_col"] == 0
        assert retrieved["numeric_col"] == Decimal("0.0")
        assert retrieved["bool_col"] is False
        assert retrieved["json_col"] == {}

        # For timestamptz, we need to handle the timezone comparison
        # The database might return a datetime with a different timezone representation
        # but equivalent time
        retrieved_timestamptz = retrieved["timestamptz_col"]
        expected_timestamptz = edge_cases["timestamptz_col"]

        # Compare the UTC timestamps instead of the datetime objects directly
        assert retrieved_timestamptz.astimezone(UTC).replace(
            tzinfo=None
        ) == expected_timestamptz.astimezone(UTC).replace(tzinfo=None)


@pytest.fixture
async def aggregate_table(tables_service: TablesService) -> Table:
    """Create a typed table with representative rows for aggregation tests."""
    table = await tables_service.create_table(
        TableCreate(
            name="aggregate_table",
            columns=[
                TableColumnCreate(name="text_value", type=SqlType.TEXT),
                TableColumnCreate(
                    name="select_value",
                    type=SqlType.SELECT,
                    options=["red", "blue"],
                ),
                TableColumnCreate(name="integer_value", type=SqlType.INTEGER),
                TableColumnCreate(name="numeric_value", type=SqlType.NUMERIC),
                TableColumnCreate(name="boolean_value", type=SqlType.BOOLEAN),
                TableColumnCreate(name="event_date", type=SqlType.DATE),
                TableColumnCreate(name="event_at", type=SqlType.TIMESTAMPTZ),
                TableColumnCreate(name="payload", type=SqlType.JSONB),
                TableColumnCreate(
                    name="tags",
                    type=SqlType.MULTI_SELECT,
                    options=["one", "two"],
                ),
            ],
        )
    )
    await tables_service.batch_insert_rows(
        table,
        [
            {
                "text_value": "alpha",
                "select_value": "red",
                "integer_value": 1,
                "numeric_value": Decimal("1.5"),
                "boolean_value": True,
                "event_date": date(2026, 3, 8),
                "event_at": datetime(2026, 3, 8, 6, 30, tzinfo=UTC),
                "payload": {"kind": "first"},
                "tags": ["one"],
            },
            {
                "text_value": "alpha",
                "select_value": "red",
                "integer_value": 3,
                "numeric_value": Decimal("2.5"),
                "boolean_value": True,
                "event_date": date(2026, 3, 8),
                "event_at": datetime(2026, 3, 8, 7, 30, tzinfo=UTC),
                "payload": {"kind": "second"},
                "tags": ["two"],
            },
            {
                "text_value": "beta",
                "select_value": "blue",
                "integer_value": 5,
                "numeric_value": None,
                "boolean_value": False,
                "event_date": date(2026, 3, 9),
                "event_at": datetime(2026, 3, 9, 4, 30, tzinfo=UTC),
                "payload": {"kind": "third"},
                "tags": [],
            },
        ],
    )
    return table


@pytest.mark.anyio
class TestTableAggregations:
    @pytest.mark.parametrize(
        ("field", "expected"),
        [
            pytest.param(
                "integer_value",
                {
                    "count_value": 3,
                    "distinct_value": 3,
                    "sum_value": 9.0,
                    "mean_value": 3.0,
                    "median_value": 3.0,
                    "min_value": 1,
                    "max_value": 5,
                },
                id="integer",
            ),
            pytest.param(
                "numeric_value",
                {
                    "count_value": 2,
                    "distinct_value": 2,
                    "sum_value": 4.0,
                    "mean_value": 2.0,
                    "median_value": 2.0,
                    "min_value": 1.5,
                    "max_value": 2.5,
                },
                id="numeric",
            ),
        ],
    )
    async def test_all_aggregate_functions_on_numeric_types(
        self,
        tables_service: TablesService,
        aggregate_table: Table,
        field: str,
        expected: dict[str, int | float],
    ) -> None:
        response = await tables_service.aggregate_rows(
            aggregate_table.name,
            TableAggregateRequest(
                group_by=[],
                aggs=[
                    AggSpec(
                        function=AggFunction.COUNT, field=field, alias="count_value"
                    ),
                    AggSpec(
                        function=AggFunction.COUNT_DISTINCT,
                        field=field,
                        alias="distinct_value",
                    ),
                    AggSpec(function=AggFunction.SUM, field=field, alias="sum_value"),
                    AggSpec(function=AggFunction.MEAN, field=field, alias="mean_value"),
                    AggSpec(
                        function=AggFunction.MEDIAN,
                        field=field,
                        alias="median_value",
                    ),
                    AggSpec(function=AggFunction.MIN, field=field, alias="min_value"),
                    AggSpec(function=AggFunction.MAX, field=field, alias="max_value"),
                ],
            ),
        )

        assert response.groups == [expected]
        assert response.truncated is False

    async def test_groups_text_select_and_boolean_columns(
        self,
        tables_service: TablesService,
        aggregate_table: Table,
    ) -> None:
        response = await tables_service.aggregate_rows(
            aggregate_table.name,
            TableAggregateRequest(
                group_by=[
                    GroupBySpec(field="text_value"),
                    GroupBySpec(field="select_value"),
                    GroupBySpec(field="boolean_value"),
                ]
            ),
        )

        assert response.groups == [
            {
                "text_value": "alpha",
                "select_value": "red",
                "boolean_value": True,
                "count": 2,
            },
            {
                "text_value": "beta",
                "select_value": "blue",
                "boolean_value": False,
                "count": 1,
            },
        ]

    async def test_numeric_group_keys_preserve_decimal_precision(
        self,
        tables_service: TablesService,
    ) -> None:
        table = await tables_service.create_table(
            TableCreate(
                name="precise_numeric_groups",
                columns=[TableColumnCreate(name="value", type=SqlType.NUMERIC)],
            )
        )
        first = Decimal("9007199254740992.1")
        second = Decimal("9007199254740992.2")
        await tables_service.batch_insert_rows(
            table,
            [{"value": first}, {"value": second}],
        )

        response = await tables_service.aggregate_rows(
            table.name,
            TableAggregateRequest(group_by=[GroupBySpec(field="value")]),
        )

        assert len(response.groups) == 2
        assert {group["value"] for group in response.groups} == {first, second}
        assert all(group["count"] == 1 for group in response.groups)

    async def test_text_groups_collapse_at_256_character_prefix(
        self,
        tables_service: TablesService,
    ) -> None:
        table = await tables_service.create_table(
            TableCreate(
                name="long_text_aggregate",
                columns=[TableColumnCreate(name="message", type=SqlType.TEXT)],
            )
        )
        prefix = "x" * 256
        await tables_service.batch_insert_rows(
            table,
            [{"message": f"{prefix}a"}, {"message": f"{prefix}b"}],
        )

        response = await tables_service.aggregate_rows(
            table.name,
            TableAggregateRequest(group_by=[GroupBySpec(field="message")]),
        )

        assert response.groups == [{"message": prefix, "count": 2}]

    @pytest.mark.parametrize(
        ("bucket", "expected_group_count"),
        [
            pytest.param("hour", 3, id="hour"),
            pytest.param("day", 2, id="day"),
            pytest.param("week", 2, id="week"),
            pytest.param("month", 1, id="month"),
        ],
    )
    async def test_timestamptz_buckets_across_dst_boundary(
        self,
        tables_service: TablesService,
        aggregate_table: Table,
        bucket: TimeBucket,
        expected_group_count: int,
    ) -> None:
        response = await tables_service.aggregate_rows(
            aggregate_table.name,
            TableAggregateRequest(
                group_by=[
                    GroupBySpec(
                        field="event_at",
                        bucket=bucket,
                        timezone="America/New_York",
                    )
                ]
            ),
        )

        assert len(response.groups) == expected_group_count
        total = 0
        for group in response.groups:
            count = group["count"]
            assert isinstance(count, int)
            total += count
        assert total == 3
        assert all(
            isinstance(group["event_at"], datetime)
            and group["event_at"].tzinfo is not None
            for group in response.groups
        )
        if bucket == "day":
            assert [group["event_at"] for group in response.groups] == [
                datetime(2026, 3, 8, 5, tzinfo=UTC),
                datetime(2026, 3, 9, 4, tzinfo=UTC),
            ]

    async def test_date_bucket_is_stable_under_non_utc_session_timezone(
        self,
        tables_service: TablesService,
        aggregate_table: Table,
    ) -> None:
        await tables_service.session.execute(
            sa.text("SET LOCAL TIME ZONE 'Pacific/Auckland'")
        )

        response = await tables_service.aggregate_rows(
            aggregate_table.name,
            TableAggregateRequest(
                group_by=[GroupBySpec(field="event_date", bucket="day")]
            ),
        )

        assert response.groups == [
            {"event_date": date(2026, 3, 8), "count": 2},
            {"event_date": date(2026, 3, 9), "count": 1},
        ]

    async def test_system_timestamp_column_is_bucketable(
        self,
        tables_service: TablesService,
        aggregate_table: Table,
    ) -> None:
        response = await tables_service.aggregate_rows(
            aggregate_table.name,
            TableAggregateRequest(
                group_by=[GroupBySpec(field="created_at", bucket="day")]
            ),
        )

        assert len(response.groups) == 1
        assert isinstance(response.groups[0]["created_at"], datetime)
        assert response.groups[0]["count"] == 3

    @pytest.mark.parametrize(
        ("field", "op", "value", "expected_count"),
        [
            pytest.param("text_value", FilterOp.CONTAINS, "lph", 2, id="text"),
            pytest.param("select_value", FilterOp.EQ, "red", 2, id="select"),
            pytest.param("integer_value", FilterOp.GTE, 3, 2, id="integer"),
            pytest.param("numeric_value", FilterOp.LT, "2", 1, id="numeric"),
            pytest.param("boolean_value", FilterOp.EQ, True, 2, id="boolean"),
            pytest.param("event_date", FilterOp.EQ, "2026-03-08", 2, id="date"),
            pytest.param(
                "event_at",
                FilterOp.LT,
                "2026-03-09T00:00:00Z",
                2,
                id="timestamptz",
            ),
        ],
    )
    async def test_filters_every_supported_type(
        self,
        tables_service: TablesService,
        aggregate_table: Table,
        field: str,
        op: FilterOp,
        value: FilterValue,
        expected_count: int,
    ) -> None:
        response = await tables_service.aggregate_rows(
            aggregate_table.name,
            TableAggregateRequest(
                filters=Condition(field=field, op=op, value=value),
                group_by=[],
            ),
        )

        assert response.groups == [{"count": expected_count}]

    async def test_empty_in_list_matches_no_rows(
        self,
        tables_service: TablesService,
        aggregate_table: Table,
    ) -> None:
        response = await tables_service.aggregate_rows(
            aggregate_table.name,
            TableAggregateRequest(
                filters=Condition(
                    field="text_value",
                    op=FilterOp.IN,
                    value=[],
                ),
                group_by=[],
            ),
        )

        assert response.groups == [{"count": 0}]

    async def test_limit_truncation_min_count_and_grand_total(
        self,
        tables_service: TablesService,
        aggregate_table: Table,
    ) -> None:
        truncated = await tables_service.aggregate_rows(
            aggregate_table.name,
            TableAggregateRequest(
                group_by=[GroupBySpec(field="text_value")],
                limit=1,
            ),
        )
        assert truncated.groups == [{"text_value": "alpha", "count": 2}]
        assert truncated.truncated is True

        minimum = await tables_service.aggregate_rows(
            aggregate_table.name,
            TableAggregateRequest(
                group_by=[GroupBySpec(field="text_value")],
                min_count=2,
            ),
        )
        assert minimum.groups == [{"text_value": "alpha", "count": 2}]
        assert minimum.truncated is False

        total = await tables_service.aggregate_rows(
            aggregate_table.name,
            TableAggregateRequest(group_by=[]),
        )
        assert total.groups == [{"count": 3}]

    @pytest.mark.parametrize("field", ["payload", "tags"])
    async def test_jsonb_and_multi_select_are_rejected(
        self,
        tables_service: TablesService,
        aggregate_table: Table,
        field: str,
    ) -> None:
        with pytest.raises(TracecatValidationError, match=field):
            await tables_service.aggregate_rows(
                aggregate_table.name,
                TableAggregateRequest(group_by=[GroupBySpec(field=field)]),
            )

        with pytest.raises(TracecatValidationError, match=field):
            await tables_service.aggregate_rows(
                aggregate_table.name,
                TableAggregateRequest(
                    filters=Condition(field=field, op=FilterOp.IS_NULL),
                    group_by=[],
                ),
            )

    async def test_same_table_name_is_isolated_between_workspaces(
        self,
        tables_service: TablesService,
        other_tables_service: TablesService,
    ) -> None:
        definition = TableCreate(
            name="shared_aggregate_name",
            columns=[TableColumnCreate(name="category", type=SqlType.TEXT)],
        )
        table_a = await tables_service.create_table(definition)
        table_b = await other_tables_service.create_table(definition)
        await tables_service.batch_insert_rows(table_a, [{"category": "a"}])
        await other_tables_service.batch_insert_rows(
            table_b,
            [{"category": "b"}, {"category": "b"}],
        )

        response_a = await tables_service.aggregate_rows(
            table_a.name,
            TableAggregateRequest(group_by=[GroupBySpec(field="category")]),
        )
        response_b = await other_tables_service.aggregate_rows(
            table_b.name,
            TableAggregateRequest(group_by=[GroupBySpec(field="category")]),
        )

        assert response_a.groups == [{"category": "a", "count": 1}]
        assert response_b.groups == [{"category": "b", "count": 2}]

    async def test_forced_statement_timeout_maps_to_shared_error(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tables_service: TablesService,
    ) -> None:
        table = await tables_service.create_table(
            TableCreate(
                name="slow_aggregate",
                columns=[TableColumnCreate(name="value", type=SqlType.INTEGER)],
            )
        )
        physical_table = sa.table(
            table.name,
            sa.column("value", sa.BigInteger()),
            schema=tables_service._get_schema_name(),
        )
        await tables_service.session.execute(
            sa.insert(physical_table).from_select(
                ["value"],
                sa.select(sa.func.generate_series(1, 200_000)),
            )
        )
        monkeypatch.setattr(config, "TRACECAT__AGG_STATEMENT_TIMEOUT_MS", 1)

        with pytest.raises(TracecatQueryTimeoutError):
            await tables_service.aggregate_rows(
                table.name,
                TableAggregateRequest(
                    group_by=[],
                    aggs=[AggSpec(function=AggFunction.MEDIAN, field="value")],
                ),
            )


@pytest.fixture
async def required_row_table(tables_service: TablesService) -> Table:
    return await tables_service.create_table(
        TableCreate(
            name="required_row_values",
            columns=[
                TableColumnCreate(
                    name="record_key", type=SqlType.TEXT, nullable=False, is_index=True
                ),
                TableColumnCreate(name="description", type=SqlType.TEXT),
                TableColumnCreate(
                    name="attempts", type=SqlType.INTEGER, nullable=False, default=0
                ),
            ],
        )
    )


@pytest.mark.anyio
@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize(
    "data,code",
    [({}, "missing_required_column"), ({"record_key": None}, "null_not_allowed")],
)
async def test_required_row_input_rejected_before_write(
    tables_service: TablesService,
    required_row_table: Table,
    batch: bool,
    data: dict[str, Any],
    code: str,
) -> None:
    with pytest.raises(TableRowError) as exc:
        if batch:
            await tables_service.batch_insert_rows(
                required_row_table, [{"record_key": "valid"}, data]
            )
        else:
            await tables_service.insert_row(
                required_row_table, TableRowInsert(data=data)
            )
    assert exc.value.code == code
    assert exc.value.detail["column"] == "record_key"
    assert exc.value.__context__ is None
    assert await _list_rows(tables_service, required_row_table) == []


@pytest.mark.anyio
@pytest.mark.parametrize("batch", [False, True])
async def test_required_row_defaults_and_partial_updates(
    tables_service: TablesService, required_row_table: Table, batch: bool
) -> None:
    if batch:
        await tables_service.batch_insert_rows(
            required_row_table, [{"record_key": "first"}]
        )
        row = (await _list_rows(tables_service, required_row_table))[0]
    else:
        row = await tables_service.insert_row(
            required_row_table, TableRowInsert(data={"record_key": "first"})
        )
    assert row["attempts"] == 0
    assert row["description"] is None
    updated = await tables_service.update_row(
        required_row_table, row["id"], {"description": "updated"}
    )
    assert updated["record_key"] == "first"
    with pytest.raises(TableRowError) as exc:
        await tables_service.update_row(
            required_row_table, row["id"], {"attempts": None}
        )
    assert exc.value.code == "null_not_allowed"


@pytest.mark.anyio
@pytest.mark.parametrize("batch", [False, True])
async def test_duplicate_row_is_safe_conflict(
    tables_service: TablesService, required_row_table: Table, batch: bool
) -> None:
    data = {"record_key": "private-test-value"}
    await tables_service.insert_row(required_row_table, TableRowInsert(data=data))
    with pytest.raises(TableRowError) as exc:
        if batch:
            await tables_service.batch_insert_rows(required_row_table, [data])
        else:
            await tables_service.insert_row(
                required_row_table, TableRowInsert(data=data)
            )
    assert exc.value.code == "duplicate_value"
    assert "private-test-value" not in str(exc.value.detail)
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None
    await tables_service.session.rollback()


@pytest.mark.anyio
async def test_duplicate_row_update_is_safe_conflict(
    tables_service: TablesService, required_row_table: Table
) -> None:
    await tables_service.insert_row(
        required_row_table, TableRowInsert(data={"record_key": "private-test-value"})
    )
    row = await tables_service.insert_row(
        required_row_table, TableRowInsert(data={"record_key": "other"})
    )
    with pytest.raises(TableRowError) as exc:
        await tables_service.update_row(
            required_row_table, row["id"], {"record_key": "private-test-value"}
        )
    assert exc.value.code == "duplicate_value"
    assert exc.value.__context__ is None
    await tables_service.session.rollback()


@pytest.mark.anyio
async def test_batch_upsert_repeated_key_is_safe_conflict(
    tables_service: TablesService, required_row_table: Table
) -> None:
    with pytest.raises(TableRowError) as exc:
        await tables_service.batch_insert_rows(
            required_row_table,
            [
                {"record_key": "private-test-value", "description": "first"},
                {"record_key": "private-test-value", "description": "second"},
            ],
            upsert=True,
        )
    assert exc.value.code == "duplicate_value"
    assert "private-test-value" not in str(exc.value.detail)
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None
    await tables_service.session.rollback()
    await tables_service.session.refresh(required_row_table)
    assert await _list_rows(tables_service, required_row_table) == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    "sql_type,value",
    [
        (SqlType.TEXT, 123),
        (SqlType.JSONB, {"value": "private-test-value\u0000"}),
    ],
)
async def test_batch_invalid_database_values_are_safe_client_errors(
    tables_service: TablesService, table: Table, sql_type: SqlType, value: Any
) -> None:
    await tables_service.create_column(
        table, TableColumnCreate(name="payload", type=sql_type)
    )
    with pytest.raises(TableRowError) as exc:
        await tables_service.batch_insert_rows(table, [{"payload": value}])
    assert exc.value.code == "invalid_value"
    assert "private-test-value" not in str(exc.value.detail)
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None
    await tables_service.session.rollback()
    await tables_service.session.refresh(table)
    assert await _list_rows(tables_service, table) == []


@pytest.mark.anyio
@pytest.mark.parametrize("batch", [False, True])
async def test_database_not_null_fallback(
    tables_service: TablesService, required_row_table: Table, batch: bool
) -> None:
    # Simulate metadata lag: PostgreSQL's constraint still protects the row.
    column = next(c for c in required_row_table.columns if c.name == "record_key")
    column.nullable = True
    await tables_service.session.flush()
    with pytest.raises(TableRowError) as exc:
        if batch:
            await tables_service.batch_insert_rows(
                required_row_table, [{"description": "private-test-value"}]
            )
        else:
            await tables_service.insert_row(
                required_row_table,
                TableRowInsert(data={"description": "private-test-value"}),
            )
    assert exc.value.code == "null_not_allowed"
    assert exc.value.detail["column"] == "record_key"
    assert "private-test-value" not in str(exc.value.detail)
    assert exc.value.__context__ is None
    await tables_service.session.rollback()


@pytest.mark.parametrize(
    "value,expected",
    [
        ("true", True),
        ("false", False),
        ("1", True),
        ("0", False),
        ("TRUE", True),
        ("FaLsE", False),
        (True, True),
        (False, False),
        (1, True),
        (0, False),
        (None, None),
    ],
)
def test_boolean_sql_clause_coerces_supported_values(
    value: str | bool | int | None, expected: bool | None
) -> None:
    assert to_sql_clause(value, "enabled", SqlType.BOOLEAN).value is expected


@pytest.mark.parametrize("value", ["yes", "", 2, 1.5, {}, []])
def test_boolean_sql_clause_rejects_invalid_values(value: Any) -> None:
    with pytest.raises(TypeError):
        to_sql_clause(value, "enabled", SqlType.BOOLEAN)


@pytest.mark.anyio
@pytest.mark.parametrize("value,expected", [("FaLsE", False), (1, True)])
async def test_boolean_row_writes_preserve_supported_values(
    tables_service: TablesService,
    table: Table,
    value: str | bool | int,
    expected: bool,
) -> None:
    await tables_service.create_column(
        table, TableColumnCreate(name="enabled", type=SqlType.BOOLEAN)
    )
    await tables_service.create_unique_index(table, "name")

    row = await tables_service.insert_row(
        table, TableRowInsert(data={"name": "single", "enabled": value})
    )
    assert row["enabled"] is expected
    updated = await tables_service.update_row(table, row["id"], {"enabled": value})
    assert updated["enabled"] is expected
    upserted = await tables_service.insert_row(
        table, TableRowInsert(data={"name": "single", "enabled": value}, upsert=True)
    )
    assert upserted["enabled"] is expected

    assert (
        await tables_service.batch_insert_rows(
            table, [{"name": "batch", "enabled": value}]
        )
        == 1
    )
    assert (
        await tables_service.batch_insert_rows(
            table, [{"name": "batch", "enabled": value}], upsert=True
        )
        == 1
    )
    assert (
        await tables_service.batch_update_rows(table, [row["id"]], {"enabled": value})
        == 1
    )
    rows = await _list_rows(tables_service, table)
    assert len(rows) == 2
    assert all(result["enabled"] is expected for result in rows)


@pytest.mark.anyio
async def test_boolean_row_writes_accept_null_for_nullable_column(
    tables_service: TablesService, table: Table
) -> None:
    await tables_service.create_column(
        table, TableColumnCreate(name="enabled", type=SqlType.BOOLEAN)
    )
    await tables_service.create_unique_index(table, "name")

    row = await tables_service.insert_row(
        table, TableRowInsert(data={"name": "single", "enabled": None})
    )
    assert row["enabled"] is None
    updated = await tables_service.update_row(table, row["id"], {"enabled": True})
    assert updated["enabled"] is True
    updated = await tables_service.update_row(table, row["id"], {"enabled": None})
    assert updated["enabled"] is None
    upserted = await tables_service.insert_row(
        table, TableRowInsert(data={"name": "single", "enabled": None}, upsert=True)
    )
    assert upserted["enabled"] is None

    assert (
        await tables_service.batch_insert_rows(
            table, [{"name": "batch", "enabled": None}]
        )
        == 1
    )
    assert (
        await tables_service.batch_update_rows(table, [row["id"]], {"enabled": None})
        == 1
    )
    rows = await _list_rows(tables_service, table)
    assert len(rows) == 2
    assert all(result["enabled"] is None for result in rows)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "value,batch", [("yes", False), ("", True), (2, False), ({}, True)]
)
async def test_boolean_row_writes_reject_invalid_values_safely(
    tables_service: TablesService, table: Table, value: Any, batch: bool
) -> None:
    await tables_service.create_column(
        table, TableColumnCreate(name="enabled", type=SqlType.BOOLEAN)
    )
    with pytest.raises(TableRowError) as exc:
        if batch:
            await tables_service.batch_insert_rows(table, [{"enabled": value}])
        else:
            await tables_service.insert_row(
                table, TableRowInsert(data={"enabled": value})
            )
    assert exc.value.code == "invalid_value"
    assert exc.value.detail["column"] == "enabled"
    assert exc.value.__context__ is None
    assert await _list_rows(tables_service, table) == []


@pytest.fixture
async def search_table(tables_service: TablesService) -> Table:
    """Table with two text columns and an integer column, for search and sort."""
    table = await tables_service.create_table(
        TableCreate(
            name="search_table",
            columns=[
                TableColumnCreate(name="name", type=SqlType.TEXT),
                TableColumnCreate(name="notes", type=SqlType.TEXT),
                TableColumnCreate(name="age", type=SqlType.INTEGER),
            ],
        )
    )
    rows = [
        {"name": "charlie", "notes": "alpha one", "age": 3},
        {"name": "alpha", "notes": "bravo", "age": 1},
        {"name": "delta", "notes": "zulu", "age": 4},
        {"name": "bravo", "notes": "alpha", "age": 2},
    ]
    for row in rows:
        await tables_service.insert_row(table, TableRowInsert(data=row))
    return table


@pytest.mark.anyio
async def test_list_rows_search_column_restricts_search_to_one_column(
    tables_service: TablesService, search_table: Table
) -> None:
    params = CursorPaginationParams(limit=10)

    all_columns = await tables_service.list_rows(
        search_table, params, search_term="alpha"
    )
    assert {row["name"] for row in all_columns.items} == {"alpha", "bravo", "charlie"}

    name_only = await tables_service.list_rows(
        search_table, params, search_term="ALPHA", search_column="name"
    )
    assert [row["name"] for row in name_only.items] == ["alpha"]

    no_match = await tables_service.list_rows(
        search_table, params, search_term="zulu", search_column="name"
    )
    assert no_match.items == []


@pytest.mark.anyio
@pytest.mark.parametrize("search_column", ["age", "missing", "created_at"])
async def test_list_rows_search_column_rejects_invalid_columns(
    tables_service: TablesService, search_table: Table, search_column: str
) -> None:
    with pytest.raises(ValueError, match=search_column):
        await tables_service.list_rows(
            search_table,
            CursorPaginationParams(limit=10),
            search_term="alpha",
            search_column=search_column,
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "sort,expected",
    [
        ("asc", ["alpha", "bravo", "charlie", "delta"]),
        ("desc", ["delta", "charlie", "bravo", "alpha"]),
    ],
)
async def test_list_rows_sorts_by_text_column(
    tables_service: TablesService,
    search_table: Table,
    sort: Literal["asc", "desc"],
    expected: list[str],
) -> None:
    page = await tables_service.list_rows(
        search_table,
        CursorPaginationParams(limit=10),
        order_by="name",
        sort=sort,
    )
    assert [row["name"] for row in page.items] == expected


@pytest.mark.anyio
async def test_list_rows_column_search_with_sort_and_cursor_round_trip(
    tables_service: TablesService, search_table: Table
) -> None:
    async def list_page(cursor: str | None):
        return await tables_service.list_rows(
            search_table,
            CursorPaginationParams(limit=1, cursor=cursor),
            search_term="alpha",
            search_column="notes",
            order_by="name",
            sort="asc",
        )

    first = await list_page(None)
    assert [row["name"] for row in first.items] == ["bravo"]
    assert first.next_cursor is not None

    second = await list_page(first.next_cursor)
    assert [row["name"] for row in second.items] == ["charlie"]
    assert second.next_cursor is None
    assert second.prev_cursor is not None

    back = await list_page(second.prev_cursor)
    assert [row["name"] for row in back.items] == ["bravo"]


@pytest.mark.anyio
@pytest.mark.parametrize("search_column", ["HostName", "hostname"])
async def test_list_rows_search_column_resolves_case_normalized_name(
    tables_service: TablesService, search_column: str
) -> None:
    table = await tables_service.create_table(
        TableCreate(
            name="search_case_table",
            columns=[
                TableColumnCreate(name="HostName", type=SqlType.TEXT),
                TableColumnCreate(name="notes", type=SqlType.TEXT),
            ],
        )
    )
    assert {column.name for column in table.columns} == {"hostname", "notes"}
    for row in (
        {"hostname": "alpha", "notes": "bravo"},
        {"hostname": "bravo", "notes": "alpha"},
    ):
        await tables_service.insert_row(table, TableRowInsert(data=row))

    page = await tables_service.list_rows(
        table,
        CursorPaginationParams(limit=10),
        search_term="alpha",
        search_column=search_column,
    )
    assert [row["hostname"] for row in page.items] == ["alpha"]


@pytest.mark.anyio
@pytest.mark.parametrize("order_by", ["HostName", "hostname", "Created_At"])
async def test_list_rows_order_by_resolves_case_normalized_name(
    tables_service: TablesService, order_by: str
) -> None:
    table = await tables_service.create_table(
        TableCreate(
            name="sort_case_table",
            columns=[TableColumnCreate(name="HostName", type=SqlType.TEXT)],
        )
    )
    for hostname in ("alpha", "bravo"):
        await tables_service.insert_row(
            table, TableRowInsert(data={"hostname": hostname})
        )
    # Rows inserted in one transaction share created_at; make the order explicit.
    await tables_service.session.execute(
        sa.text(
            f"UPDATE {tables_service._full_table_name(table.name)} "
            "SET created_at = created_at + interval '1 second' "
            "WHERE hostname = 'bravo'"
        )
    )

    page = await tables_service.list_rows(
        table, CursorPaginationParams(limit=10), order_by=order_by, sort="asc"
    )
    assert [row["hostname"] for row in page.items] == ["alpha", "bravo"]


@pytest.mark.anyio
@pytest.mark.parametrize("order_by", ["missing", "not a column"])
async def test_list_rows_order_by_rejects_invalid_columns(
    tables_service: TablesService, search_table: Table, order_by: str
) -> None:
    with pytest.raises(ValueError, match=f"^Invalid order_by column: {order_by}$"):
        await tables_service.list_rows(
            search_table, CursorPaginationParams(limit=10), order_by=order_by
        )
