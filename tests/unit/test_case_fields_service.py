import uuid
from collections.abc import Iterator
from decimal import Decimal
from typing import Any, cast
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.cases.enums import (
    CaseFieldReadType,
    CasePriority,
    CaseSeverity,
    CaseStatus,
)
from tracecat.cases.schemas import (
    CaseFieldCreate,
    CaseFieldReadMinimal,
    CaseFieldUpdate,
)
from tracecat.cases.service import CaseFieldsService
from tracecat.custom_fields.types import CustomFieldColumn
from tracecat.db.models import Case, CaseFields, WorkspaceSyncResourceMapping
from tracecat.exceptions import TracecatAuthorizationError, TracecatNotFoundError
from tracecat.tables.enums import SqlType
from tracecat.workspace_sync.enums import SyncResourceType, VcsProvider

pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """Disable MinIO-dependent workflow bucket setup for these tests."""
    yield


@pytest.fixture
async def case_fields_service(
    session: AsyncSession, svc_role: Role
) -> CaseFieldsService:
    """Create a case fields service instance for testing."""
    return CaseFieldsService(session=session, role=svc_role)


@pytest.fixture
async def test_case(session: AsyncSession, svc_role: Role) -> Case:
    """Create a test case for use in field tests."""
    # Create a case directly using SQLAlchemy
    case = Case(
        workspace_id=svc_role.workspace_id if svc_role.workspace_id else uuid.uuid4(),
        case_number=1,
        summary="Test Case for Fields",
        description="This is a test case for testing fields",
        status=CaseStatus.NEW,
        priority=CasePriority.MEDIUM,
        severity=CaseSeverity.LOW,
    )
    session.add(case)
    await session.commit()
    await session.refresh(case)
    return case


@pytest.mark.anyio
class TestCaseFieldsService:
    async def test_init_requires_workspace_id(self, session: AsyncSession) -> None:
        """Test that service initialization requires a workspace ID."""
        # Create a role without workspace_id
        role_without_workspace = Role(
            type="service",
            user_id=uuid.uuid4(),
            workspace_id=None,
            service_id="tracecat-service",
            scopes=SERVICE_PRINCIPAL_SCOPES["tracecat-service"],
        )

        # Attempt to create service without workspace should raise error
        with pytest.raises(TracecatAuthorizationError):
            CaseFieldsService(session=session, role=role_without_workspace)

    @pytest.mark.parametrize(
        ("name", "column_type", "field_schema", "expected_type", "reserved"),
        [
            pytest.param(
                "last_seen_at",
                "timestamp with time zone",
                None,
                CaseFieldReadType.TIMESTAMPTZ,
                False,
                id="timestamptz",
            ),
            pytest.param(
                "case_id",
                "uuid",
                None,
                CaseFieldReadType.UUID,
                True,
                id="reserved-uuid",
            ),
            pytest.param(
                "severity_band",
                "text",
                {"severity_band": {"type": "SELECT", "options": ["low", "high"]}},
                CaseFieldReadType.SELECT,
                False,
                id="schema-type-metadata",
            ),
        ],
    )
    async def test_case_field_read_type(
        self,
        name: str,
        column_type: str,
        field_schema: dict[str, Any] | None,
        expected_type: CaseFieldReadType,
        reserved: bool,
    ) -> None:
        column = CustomFieldColumn(
            name=name,
            type=column_type,
            nullable=True,
            default=None,
            comment=None,
        )

        field = CaseFieldReadMinimal.from_column(column, field_schema=field_schema)
        assert field.type is expected_type
        assert field.reserved is reserved
        if field_schema is not None:
            assert field.options == ["low", "high"]

    @pytest.mark.parametrize(
        ("field_id", "field_type", "field_schema", "expected_display_name"),
        [
            (
                "analyst_verdict",
                "text",
                {
                    "analyst_verdict": {
                        "type": "TEXT",
                        "display_name": "Analyst Verdict",
                    }
                },
                "Analyst Verdict",
            ),
            (
                "analyst_verdict",
                "text",
                {"analyst_verdict": {"type": "TEXT"}},
                "analyst_verdict",
            ),
            ("analyst_verdict", "text", None, "analyst_verdict"),
            ("case_id", "uuid", None, "case_id"),
        ],
    )
    async def test_case_field_read_display_name(
        self,
        field_id: str,
        field_type: str,
        field_schema: dict[str, Any] | None,
        expected_display_name: str,
    ) -> None:
        """Read display names from metadata and fall back to the field ID."""
        column = CustomFieldColumn(
            name=field_id,
            type=field_type,
            nullable=True,
            default=None,
            comment=None,
        )

        field = CaseFieldReadMinimal.from_column(column, field_schema=field_schema)

        assert field.id == field_id
        assert field.name == field_id
        assert field.display_name == expected_display_name

    async def test_create_field(self, case_fields_service: CaseFieldsService) -> None:
        """Test creating a case field."""
        # Create field parameters
        field_params = CaseFieldCreate(
            name="test_field",
            type=SqlType.TEXT,
        )

        # Mock the editor.create_column method
        with patch.object(
            case_fields_service.editor, "create_column"
        ) as mock_create_column:
            # Call the create_field method
            await case_fields_service.create_field(field_params)

            # Verify the method was called with the right parameters
            mock_create_column.assert_called_once_with(field_params)

    async def test_write_field_display_name_metadata(
        self,
        case_fields_service: CaseFieldsService,
    ) -> None:
        """Write, preserve, and backfill field display-name metadata."""
        with (
            patch.object(case_fields_service.editor, "create_column"),
            patch.object(case_fields_service.editor, "update_column"),
        ):
            await case_fields_service.create_field(
                CaseFieldCreate(
                    name="analyst_verdict",
                    display_name="Analyst Verdict",
                    type=SqlType.TEXT,
                )
            )
            schema = await case_fields_service.get_field_schema()
            assert schema["analyst_verdict"]["display_name"] == "Analyst Verdict"

            await case_fields_service.create_field(
                CaseFieldCreate(name="legacy_field", type=SqlType.TEXT)
            )
            schema = await case_fields_service.get_field_schema()
            assert schema["legacy_field"]["display_name"] == "legacy_field"

            await case_fields_service.update_field(
                "analyst_verdict",
                CaseFieldUpdate(display_name="Analyst decision"),
            )
            schema = await case_fields_service.get_field_schema()
            assert schema["analyst_verdict"]["display_name"] == "Analyst decision"

            await case_fields_service.update_field(
                "analyst_verdict",
                CaseFieldUpdate(nullable=True),
            )
            schema = await case_fields_service.get_field_schema()
            assert schema["analyst_verdict"]["display_name"] == "Analyst decision"

            await case_fields_service._update_field_schema(
                "legacy_field",
                {"type": "TEXT"},
            )
            await case_fields_service.update_field(
                "legacy_field",
                CaseFieldUpdate(nullable=True),
            )
            schema = await case_fields_service.get_field_schema()
            assert schema["legacy_field"]["display_name"] == "legacy_field"

    async def test_create_field_rejects_internal_name(
        self, case_fields_service: CaseFieldsService
    ) -> None:
        """Internal/system-managed column names should be rejected."""
        with pytest.raises(ValueError, match="reserved for internal use"):
            await case_fields_service.create_field(
                CaseFieldCreate(name="__tc_workspace_id", type=SqlType.TEXT)
            )

        with pytest.raises(ValueError, match="reserved for internal use"):
            await case_fields_service.create_field(
                CaseFieldCreate(name="__TC_workspace_id", type=SqlType.TEXT)
            )

    async def test_create_field_rejects_internal_namespace_prefix(
        self, case_fields_service: CaseFieldsService
    ) -> None:
        """The internal Tracecat namespace prefix should be reserved."""
        with pytest.raises(ValueError, match="reserved for internal use"):
            await case_fields_service.create_field(
                CaseFieldCreate(name="__tc_shadow", type=SqlType.TEXT)
            )

    async def test_update_field(self, case_fields_service: CaseFieldsService) -> None:
        """Test updating a case field."""
        # Create field update parameters
        field_update = CaseFieldUpdate(
            name="updated_field",
        )

        # Mock the editor.update_column method
        with patch.object(
            case_fields_service.editor, "update_column"
        ) as mock_update_column:
            # Call the update_field method
            await case_fields_service.update_field("test_field", field_update)

            # Verify the method was called with the right parameters
            mock_update_column.assert_called_once_with("test_field", field_update)

    async def test_update_field_rename_moves_workspace_sync_mapping(
        self,
        session: AsyncSession,
        svc_role: Role,
        case_fields_service: CaseFieldsService,
    ) -> None:
        """Renaming a synced case field must keep its Git source identity."""
        definition = CaseFields(
            workspace_id=svc_role.workspace_id,
            schema={"external_ref": {"type": "TEXT"}},
        )
        session.add(definition)
        await session.flush()
        old_local_id = uuid.uuid5(definition.id, "external_ref")
        github_mapping = WorkspaceSyncResourceMapping(
            workspace_id=svc_role.workspace_id,
            provider=VcsProvider.GITHUB.value,
            resource_type=SyncResourceType.CASE_FIELD.value,
            source_id="external_ref",
            source_path="case_fields/external_ref.yml",
            local_id=old_local_id,
        )
        gitlab_mapping = WorkspaceSyncResourceMapping(
            workspace_id=svc_role.workspace_id,
            provider=VcsProvider.GITLAB.value,
            resource_type=SyncResourceType.CASE_FIELD.value,
            source_id="external_ref",
            source_path="case_fields/external_ref.yml",
            local_id=old_local_id,
        )
        session.add_all([github_mapping, gitlab_mapping])
        await session.flush()

        with patch.object(case_fields_service.editor, "update_column"):
            await case_fields_service.update_field(
                "external_ref",
                CaseFieldUpdate(name="vendor_ticket_id"),
            )

        new_local_id = uuid.uuid5(definition.id, "vendor_ticket_id")
        await session.refresh(github_mapping)
        await session.refresh(gitlab_mapping)
        assert github_mapping.source_id == "external_ref"
        assert github_mapping.source_path == "case_fields/external_ref.yml"
        assert github_mapping.local_id == new_local_id
        assert gitlab_mapping.source_id == "external_ref"
        assert gitlab_mapping.source_path == "case_fields/external_ref.yml"
        assert gitlab_mapping.local_id == new_local_id

    async def test_update_field_required_on_closure_without_schema_entry(
        self, case_fields_service: CaseFieldsService
    ) -> None:
        """required_on_closure must persist even when the field has no schema entry.

        Regression: when a field existed physically but had no entry in the
        CaseFields.schema JSONB, update_field silently skipped the schema
        write because field_type resolved to None.
        """
        reflected_column = CustomFieldColumn(
            name="my_field",
            type="text",
            nullable=True,
            default=None,
            comment=None,
        )

        with (
            patch.object(
                case_fields_service,
                "get_field_schema",
                return_value={},
            ),
            patch.object(
                case_fields_service.editor,
                "update_column",
            ),
            patch.object(
                case_fields_service,
                "get_columns",
                return_value=[reflected_column],
            ),
            patch.object(
                case_fields_service,
                "_update_field_schema",
            ) as mock_update_schema,
            patch.object(case_fields_service.session, "commit"),
        ):
            await case_fields_service.update_field(
                "my_field",
                CaseFieldUpdate(required_on_closure=True),
            )

            mock_update_schema.assert_called_once_with(
                "my_field",
                {
                    "type": "TEXT",
                    "display_name": "my_field",
                    "required_on_closure": True,
                },
            )

    async def test_update_field_multi_select_default_without_type(
        self, case_fields_service: CaseFieldsService
    ) -> None:
        """Updating a MULTI_SELECT default without resending the type must render JSON."""
        await case_fields_service.create_field(
            CaseFieldCreate(
                name="multi_default_field",
                type=SqlType.MULTI_SELECT,
                options=["alpha", "beta", "gamma"],
                default=["beta"],
            )
        )

        await case_fields_service.update_field(
            "multi_default_field",
            CaseFieldUpdate(default=["beta", "gamma"]),
        )

        columns = await case_fields_service.editor.get_columns()
        column = next(c for c in columns if c["name"] == "multi_default_field")
        default_sql = column["default"]
        assert default_sql is not None
        assert '["beta", "gamma"]' in default_sql or '["beta","gamma"]' in default_sql

    async def test_update_field_accepts_unchanged_name(
        self, case_fields_service: CaseFieldsService
    ) -> None:
        """A PATCH that resends the field's current name must not try to rename it."""
        await case_fields_service.create_field(
            CaseFieldCreate(name="round_trip_field", type=SqlType.TEXT)
        )

        await case_fields_service.update_field(
            "round_trip_field",
            CaseFieldUpdate(name="round_trip_field", display_name="Round trip"),
        )

        field_schema = await case_fields_service.get_field_schema()
        assert field_schema["round_trip_field"]["display_name"] == "Round trip"
        columns = await case_fields_service.editor.get_columns()
        assert any(c["name"] == "round_trip_field" for c in columns)

    async def test_update_field_rejects_case_only_rename(
        self, case_fields_service: CaseFieldsService
    ) -> None:
        """A case-only rename must fail instead of moving metadata off the column."""
        await case_fields_service.create_field(
            CaseFieldCreate(name="case_only_field", type=SqlType.TEXT)
        )

        with pytest.raises(DBAPIError):
            await case_fields_service.update_field(
                "case_only_field",
                CaseFieldUpdate(name="Case_Only_Field", display_name="Renamed"),
            )

    async def test_field_defaults_round_trip_quotes_and_backslashes(
        self, case_fields_service: CaseFieldsService, test_case: Case
    ) -> None:
        """Case field defaults keep quotes, backslashes and escaped JSON quotes."""
        text_default = "C:\\temp\\new 'single' \"double\" \\' 100%"
        json_default = {
            "quote": 'say "hi"',
            "path": "C:\\temp\\new",
            "escaped": '{"inner": "\\"x\\""}',
        }
        await case_fields_service.create_field(
            CaseFieldCreate(
                name="text_default", type=SqlType.TEXT, default=text_default
            )
        )
        await case_fields_service.create_field(
            CaseFieldCreate(
                name="json_default", type=SqlType.JSONB, default=json_default
            )
        )
        await case_fields_service.create_field(
            CaseFieldCreate(name="updated_default", type=SqlType.TEXT)
        )
        await case_fields_service.update_field(
            "updated_default", CaseFieldUpdate(default=text_default)
        )

        row = await case_fields_service.upsert_field_values(test_case, {})

        assert row["text_default"] == text_default
        assert row["json_default"] == json_default
        assert row["updated_default"] == text_default

    async def test_update_field_rejects_internal_name(
        self, case_fields_service: CaseFieldsService
    ) -> None:
        """Updating an internal/system-managed column should be rejected."""
        with pytest.raises(ValueError, match="reserved for internal use"):
            await case_fields_service.update_field(
                "__tc_workspace_id", CaseFieldUpdate(name="updated_field")
            )

    async def test_update_field_rejects_rename_to_internal_name(
        self, case_fields_service: CaseFieldsService
    ) -> None:
        """Renaming a field to an internal/system-managed name should be rejected."""
        with pytest.raises(ValueError, match="reserved for internal use"):
            await case_fields_service.update_field(
                "test_field", CaseFieldUpdate(name="__tc_workspace_id")
            )

    async def test_update_field_rejects_sql_injection_like_field_id(
        self,
        case_fields_service: CaseFieldsService,
    ) -> None:
        """Reject field IDs that are not valid SQL identifiers before DDL runs."""
        await case_fields_service.create_field(
            CaseFieldCreate(
                name="safe_field",
                type=SqlType.TEXT,
            )
        )

        with pytest.raises(ValueError, match="Identifier must"):
            await case_fields_service.update_field(
                'safe_field"; DROP TABLE case_fields; --',
                CaseFieldUpdate(default="still text"),
            )

    async def test_update_field_reports_changes_rejected_by_existing_rows(
        self,
        session: AsyncSession,
        case_fields_service: CaseFieldsService,
        test_case: Case,
    ) -> None:
        await case_fields_service.create_field(
            CaseFieldCreate(name="notes", type=SqlType.TEXT)
        )
        await case_fields_service.create_field(
            CaseFieldCreate(name="label", type=SqlType.TEXT)
        )
        await case_fields_service.upsert_field_values(test_case, {"label": "alpha"})

        cases: list[tuple[str, CaseFieldUpdate, type[Exception], str]] = [
            ("missing", CaseFieldUpdate(name="renamed"), TracecatNotFoundError, ""),
            ("notes", CaseFieldUpdate(nullable=False), ValueError, "existing rows"),
            (
                "label",
                CaseFieldUpdate(type=SqlType.INTEGER),
                ValueError,
                "Column type is incompatible",
            ),
        ]
        for field_id, params, error, match in cases:
            with pytest.raises(error, match=match):
                async with session.begin_nested():
                    await case_fields_service.update_field(field_id, params)

    async def test_delete_field(self, case_fields_service: CaseFieldsService) -> None:
        """Test deleting a case field."""
        # Mock the editor.delete_column method
        with patch.object(
            case_fields_service.editor, "delete_column"
        ) as mock_delete_column:
            # Call the delete_field method
            await case_fields_service.delete_field("test_field")

            # Verify the method was called with the right parameters
            mock_delete_column.assert_called_once_with("test_field")

    async def test_delete_field_reserved(
        self, case_fields_service: CaseFieldsService
    ) -> None:
        """Test that deleting a reserved field raises an error."""
        # Try to delete a reserved field (using a field from the CaseFields model)
        with pytest.raises(ValueError, match="Field case_id is a reserved field"):
            await case_fields_service.delete_field("case_id")

    async def test_delete_field_missing_column_raises_not_found(
        self, session: AsyncSession, case_fields_service: CaseFieldsService
    ) -> None:
        """Deleting a field whose column is already gone is a 404, not a 500."""
        await case_fields_service.create_field(
            CaseFieldCreate(name="notes", type=SqlType.TEXT)
        )
        await case_fields_service.delete_field("notes")

        with pytest.raises(TracecatNotFoundError, match="Column not found"):
            async with session.begin_nested():
                await case_fields_service.delete_field("notes")

    async def test_get_fields_none(
        self, case_fields_service: CaseFieldsService, test_case: Case
    ) -> None:
        """Test getting fields when case has no row in the workspace table."""
        # Initialize the schema but don't create any rows
        await case_fields_service.initialize_workspace_schema()

        # Get fields for the case - should return None since no row exists
        fields = await case_fields_service.get_fields(test_case)

        # Verify no fields were returned
        assert fields is None

    async def test_get_fields(
        self,
        case_fields_service: CaseFieldsService,
        test_case: Case,
        session: AsyncSession,
    ) -> None:
        """Test getting fields for a case with field values."""
        await case_fields_service.create_field(
            CaseFieldCreate(name="custom_field1", type=SqlType.TEXT)
        )
        await case_fields_service.create_field(
            CaseFieldCreate(name="custom_field2", type=SqlType.INTEGER)
        )
        assert await case_fields_service.get_fields(test_case) is None

        await case_fields_service.upsert_field_values(
            test_case, {"custom_field1": "test value", "custom_field2": 123}
        )
        fields = await case_fields_service.get_fields(test_case)

        assert fields is not None
        assert fields["case_id"] == test_case.id
        assert fields["custom_field1"] == "test value"
        assert fields["custom_field2"] == 123

    async def test_list_fields_does_not_create_missing_table(
        self, case_fields_service: CaseFieldsService
    ) -> None:
        """A read on a workspace without the table returns nothing and runs no DDL."""
        assert await case_fields_service.list_fields() == []
        assert await case_fields_service.get_columns() is None

    async def test_columns_follow_ddl_and_rollback(
        self, session: AsyncSession, svc_role: Role
    ) -> None:
        """Columns read by a new service reflect DDL and rollbacks from others."""
        await CaseFieldsService(session, svc_role).create_field(
            CaseFieldCreate(name="first", type=SqlType.TEXT)
        )

        async def names() -> set[str]:
            columns = await CaseFieldsService(session, svc_role).list_fields()
            return {column["name"] for column in columns}

        assert "first" in await names()
        await CaseFieldsService(session, svc_role).create_field(
            CaseFieldCreate(name="second", type=SqlType.TEXT)
        )
        assert {"first", "second"} <= await names()

        # Uncommitted DDL is visible in its transaction and gone after rollback.
        await CaseFieldsService(session, svc_role).editor.create_column(
            CaseFieldCreate(name="rolled_back", type=SqlType.TEXT)
        )
        assert "rolled_back" in await names()
        await session.rollback()
        assert "rolled_back" not in await names()

        await CaseFieldsService(session, svc_role).delete_field("second")
        assert "second" not in await names()

    async def test_columns_match_sqlalchemy_reflection(
        self, session: AsyncSession, svc_role: Role
    ) -> None:
        """Definitions read from the catalog match the old reflection path.

        Covers every field type with a default, the reserved columns, and a
        legacy column with a type modifier, NOT NULL and no schema entry.
        """
        service = CaseFieldsService(session, svc_role)
        defaults: dict[SqlType, Any] = {
            SqlType.TEXT: "it's here",
            SqlType.INTEGER: 7,
            SqlType.NUMERIC: Decimal("1.5"),
            SqlType.DATE: "2026-01-02",
            SqlType.BOOLEAN: True,
            SqlType.TIMESTAMPTZ: "2026-01-02T03:04:05+00:00",
            SqlType.JSONB: {"a": 1},
            SqlType.SELECT: "high",
            SqlType.MULTI_SELECT: ["high"],
        }
        for sql_type, default in defaults.items():
            options = (
                ["low", "high"]
                if sql_type in (SqlType.SELECT, SqlType.MULTI_SELECT)
                else None
            )
            await service.create_field(
                CaseFieldCreate(
                    name=f"f_{sql_type.value.lower()}",
                    type=sql_type,
                    default=default,
                    options=options,
                )
            )
        await session.execute(
            sa.text(
                f"ALTER TABLE {service._full_table_name()} ADD COLUMN legacy_seen_at"
                " timestamp(3) with time zone NOT NULL DEFAULT now()"
            )
        )

        field_schema = await service.get_field_schema()
        reflected = await service.editor.get_columns()
        columns = await CaseFieldsService(session, svc_role).get_columns()

        assert columns is not None
        assert [column["name"] for column in columns] == [
            column["name"] for column in reflected
        ]
        # With and without the schema: without it, the type comes from the
        # catalog for every column, not only legacy and reserved ones.
        for schema in (field_schema, None):
            assert [
                CaseFieldReadMinimal.from_column(column, field_schema=schema)
                for column in columns
            ] == [
                CaseFieldReadMinimal.from_column(
                    cast(CustomFieldColumn, column), field_schema=schema
                )
                for column in reflected
            ]
        physical_types = {
            column["name"]: CaseFieldReadMinimal.from_column(column).type
            for column in columns
        }
        assert {
            name: physical_types[name]
            for name in physical_types
            if name.startswith("f_")
        } == {
            "f_text": CaseFieldReadType.TEXT,
            "f_integer": CaseFieldReadType.INTEGER,
            "f_numeric": CaseFieldReadType.NUMERIC,
            "f_date": CaseFieldReadType.DATE,
            "f_boolean": CaseFieldReadType.BOOLEAN,
            "f_timestamptz": CaseFieldReadType.TIMESTAMPTZ,
            "f_jsonb": CaseFieldReadType.JSONB,
            "f_select": CaseFieldReadType.TEXT,
            "f_multi_select": CaseFieldReadType.JSONB,
        }
        definitions = {
            definition.id: definition
            for definition in await service.list_field_definitions()
        }
        assert definitions["legacy_seen_at"].type is CaseFieldReadType.TIMESTAMPTZ
        assert definitions["legacy_seen_at"].nullable is False
        assert {"id", "case_id", "created_at", "updated_at"} <= {
            field_id for field_id, d in definitions.items() if d.reserved
        }

    async def test_read_fields_reads_the_catalog_once(
        self,
        session: AsyncSession,
        case_fields_service: CaseFieldsService,
        test_case: Case,
    ) -> None:
        """A case read runs one catalog statement and no SQLAlchemy reflection."""
        await case_fields_service.create_field(
            CaseFieldCreate(name="verdict", type=SqlType.TEXT)
        )
        await case_fields_service.upsert_field_values(test_case, {"verdict": "benign"})
        await session.commit()

        statements: list[str] = []

        def record(*args: Any) -> None:
            statements.append(args[2])

        connection = (await session.connection()).sync_connection
        assert connection is not None
        event.listen(connection, "before_cursor_execute", record)
        try:
            fields = await CaseFieldsService(
                session, case_fields_service.role
            ).read_fields(test_case)
        finally:
            event.remove(connection, "before_cursor_execute", record)

        assert {field.id: field.value for field in fields}["verdict"] == "benign"
        # to_regclass, the column read, the value row, the field schema.
        assert len(statements) == 4
        assert sum("pg_attribute" in statement for statement in statements) == 1
        assert not any("pg_enum" in statement for statement in statements)

    async def test_same_service_sees_its_own_uncommitted_rename(
        self, case_fields_service: CaseFieldsService, test_case: Case
    ) -> None:
        """Columns are read per call, so DDL earlier in the transaction is seen."""
        await case_fields_service.create_field(
            CaseFieldCreate(name="before", type=SqlType.TEXT)
        )
        await case_fields_service.upsert_field_values(test_case, {"before": "kept"})
        assert "before" in {
            field.id for field in await case_fields_service.read_fields(test_case)
        }

        await case_fields_service.update_field(
            "before", CaseFieldUpdate(name="after"), commit=False
        )

        values = {
            field.id: field.value
            for field in await case_fields_service.read_fields(test_case)
        }
        assert values["after"] == "kept"
        assert "before" not in values
        assert await case_fields_service.batch_get_fields(
            [test_case.id], ["after"]
        ) == {test_case.id: {"after": "kept"}}

    async def test_batch_get_fields_selects_only_requested_columns(
        self,
        case_fields_service: CaseFieldsService,
        test_case: Case,
    ) -> None:
        """Batch hydration should return only explicitly requested field IDs."""
        await case_fields_service.create_field(
            CaseFieldCreate(name="custom_field1", type=SqlType.TEXT)
        )
        await case_fields_service.create_field(
            CaseFieldCreate(name="custom_field2", type=SqlType.INTEGER)
        )
        await case_fields_service.upsert_field_values(
            test_case,
            {"custom_field1": "alpha", "custom_field2": 123},
        )

        fields_by_case = await case_fields_service.batch_get_fields(
            [test_case.id], ["custom_field2"]
        )

        assert fields_by_case == {test_case.id: {"custom_field2": 123}}

    async def test_batch_get_fields_uses_reflected_columns_when_schema_missing(
        self,
        case_fields_service: CaseFieldsService,
        test_case: Case,
    ) -> None:
        """Reflected columns should keep hydration working when schema metadata is stale."""
        await case_fields_service.create_field(
            CaseFieldCreate(name="custom_field1", type=SqlType.TEXT)
        )
        await case_fields_service.create_field(
            CaseFieldCreate(name="custom_field2", type=SqlType.INTEGER)
        )
        await case_fields_service.upsert_field_values(
            test_case,
            {"custom_field1": "alpha", "custom_field2": 123},
        )

        reflected_columns = [
            {
                "name": "custom_field1",
                "type": sa.types.String(),
                "nullable": True,
                "default": None,
                "comment": None,
            },
            {
                "name": "custom_field2",
                "type": sa.types.Integer(),
                "nullable": True,
                "default": None,
                "comment": None,
            },
        ]

        with (
            patch.object(case_fields_service, "get_field_schema", return_value={}),
            patch.object(
                case_fields_service,
                "get_columns",
                return_value=reflected_columns,
            ),
        ):
            fields_by_case = await case_fields_service.batch_get_fields(
                [test_case.id], ["custom_field2"]
            )

        assert fields_by_case == {test_case.id: {"custom_field2": 123}}

    @pytest.mark.parametrize("with_cases", [True, False])
    @pytest.mark.parametrize(
        ("field_id", "error"),
        [
            ("case_id", "reserved field"),
            ("CASE_ID", "reserved field"),
            ("__tc_workspace_id", "reserved for internal use"),
        ],
    )
    async def test_batch_get_fields_rejects_reserved_and_internal_field_ids(
        self,
        case_fields_service: CaseFieldsService,
        test_case: Case,
        with_cases: bool,
        field_id: str,
        error: str,
    ) -> None:
        """Reserved and internal columns are rejected, even for empty result pages."""
        case_ids = [test_case.id] if with_cases else []
        with pytest.raises(ValueError, match=error):
            await case_fields_service.batch_get_fields(case_ids, [field_id])

    async def test_upsert_field_values(
        self, case_fields_service: CaseFieldsService, test_case: Case
    ) -> None:
        """Test upserting field values for a case."""
        # Field values to upsert
        fields_data = {"custom_field1": "test value", "custom_field2": 123}

        # Mock result from editor.update_row
        mock_result = {"id": uuid.uuid4(), "case_id": test_case.id, **fields_data}

        # Mock the editor methods
        with (
            patch.object(
                case_fields_service, "ensure_workspace_row"
            ) as mock_ensure_row,
            patch.object(
                case_fields_service, "normalize_field_values", return_value=fields_data
            ) as mock_normalize_fields,
            patch.object(case_fields_service.editor, "update_row") as mock_update_row,
        ):
            mock_ensure_row.return_value = uuid.uuid4()
            mock_update_row.return_value = mock_result

            # Upsert field values
            result = await case_fields_service.upsert_field_values(
                test_case, fields_data
            )

            # Verify the result matches the full mock_result
            assert result == mock_result
            mock_ensure_row.assert_called_once_with(test_case.id)
            mock_normalize_fields.assert_called_once_with(fields_data)
            mock_update_row.assert_called_once()

            # Verify the call arguments
            call_kwargs = mock_update_row.call_args.kwargs
            assert "row_id" in call_kwargs
            assert "data" in call_kwargs
            assert call_kwargs["data"] == fields_data

    async def test_upsert_field_values_preserves_numeric_strings(
        self, case_fields_service: CaseFieldsService, test_case: Case
    ) -> None:
        """Numeric strings should be normalized to Decimal before persistence."""
        fields_data = {"numeric_field": "1.30"}
        mock_result = {
            "id": uuid.uuid4(),
            "case_id": test_case.id,
            "numeric_field": Decimal("1.30"),
        }

        with (
            patch.object(
                case_fields_service, "ensure_workspace_row"
            ) as mock_ensure_row,
            patch.object(
                case_fields_service,
                "get_field_schema",
                return_value={"numeric_field": {"type": "NUMERIC"}},
            ),
            patch.object(
                case_fields_service,
                "get_columns",
                return_value=[{"name": "numeric_field", "type": "NUMERIC"}],
            ),
            patch.object(case_fields_service.editor, "update_row") as mock_update_row,
        ):
            mock_ensure_row.return_value = uuid.uuid4()
            mock_update_row.return_value = mock_result

            result = await case_fields_service.upsert_field_values(
                test_case, fields_data
            )

            assert result == mock_result
            call_kwargs = mock_update_row.call_args.kwargs
            assert call_kwargs["data"] == {"numeric_field": Decimal("1.30")}

    async def test_normalize_field_values_reflection_overrides_stale_schema(
        self, case_fields_service: CaseFieldsService
    ) -> None:
        """Physical column types should win when schema metadata is stale."""
        with (
            patch.object(
                case_fields_service,
                "get_field_schema",
                return_value={"numeric_field": {"type": "TEXT"}},
            ),
            patch.object(
                case_fields_service,
                "get_columns",
                return_value=[{"name": "numeric_field", "type": "NUMERIC"}],
            ),
        ):
            normalized = await case_fields_service.normalize_field_values(
                {"numeric_field": "1.30"}
            )

        assert normalized == {"numeric_field": Decimal("1.30")}

    async def test_upsert_field_values_empty_fields(
        self, case_fields_service: CaseFieldsService, test_case: Case
    ) -> None:
        """Test upserting with empty fields returns row without updates."""
        # Mock the editor methods
        mock_row_id = uuid.uuid4()
        mock_row = {"id": mock_row_id, "case_id": test_case.id}

        with (
            patch.object(
                case_fields_service, "ensure_workspace_row"
            ) as mock_ensure_row,
            patch.object(case_fields_service.editor, "get_row") as mock_get_row,
        ):
            mock_ensure_row.return_value = mock_row_id
            mock_get_row.return_value = mock_row

            # Upsert with empty fields
            result = await case_fields_service.upsert_field_values(test_case, {})

            # Should call get_row instead of update_row when fields is empty
            assert result == mock_row
            mock_ensure_row.assert_called_once_with(test_case.id)
            mock_get_row.assert_called_once_with(row_id=mock_row_id)

    async def test_upsert_field_values_rejects_internal_column(
        self, case_fields_service: CaseFieldsService, test_case: Case
    ) -> None:
        """Internal/system-managed field values should be rejected."""
        with (
            pytest.raises(ValueError, match="reserved for internal use"),
            patch.object(
                case_fields_service, "ensure_workspace_row"
            ) as mock_ensure_workspace_row,
        ):
            await case_fields_service.upsert_field_values(
                test_case, {"__tc_workspace_id": str(uuid.uuid4())}
            )

        mock_ensure_workspace_row.assert_not_called()

    async def test_ensure_workspace_row_reuses_existing_row_on_case_conflict(
        self,
        case_fields_service: CaseFieldsService,
        test_case: Case,
        session: AsyncSession,
    ) -> None:
        """Ensure conflict on case_id reuses the existing workspace row."""
        await case_fields_service.initialize_workspace_schema()

        # Build a SQLAlchemy Table object matching the workspace table structure
        workspace_table = sa.Table(
            case_fields_service.sanitized_table_name,
            sa.MetaData(),
            sa.Column("id", sa.UUID, primary_key=True),
            sa.Column("case_id", sa.UUID, nullable=False),
            schema=case_fields_service.schema_name,
        )

        # Seed workspace table with an existing row for the case_id
        existing_row_id = uuid.uuid4()
        insert_stmt = sa.insert(workspace_table).values(
            id=existing_row_id, case_id=test_case.id
        )
        await session.execute(insert_stmt)

        # Call _ensure_workspace_row - should return the existing row id
        returned_id = await case_fields_service.ensure_workspace_row(test_case.id)

        # Verify the returned ID is the existing row's ID
        assert returned_id == existing_row_id

        # Verify the workspace row keeps its original id
        select_stmt = sa.select(workspace_table.c.id, workspace_table.c.case_id).where(
            workspace_table.c.case_id == test_case.id
        )
        result = await session.execute(select_stmt)
        row = result.one()
        assert row.id == existing_row_id
        assert row.case_id == test_case.id

    async def test_ensure_schema_ready_creates_if_missing(
        self, case_fields_service: CaseFieldsService, session: AsyncSession
    ) -> None:
        """Test that _ensure_schema_ready creates schema if it doesn't exist."""
        # Ensure schema doesn't exist initially
        assert case_fields_service._schema_initialized is False

        # Call _ensure_schema_ready
        await case_fields_service._ensure_schema_ready()

        # Verify schema is now initialized
        assert case_fields_service._schema_initialized is True

        # Verify the actual schema and table exist
        conn = await session.connection()

        def check_exists(sync_conn: sa.Connection) -> bool:
            inspector = sa.inspect(sync_conn)
            return inspector.has_schema(
                case_fields_service.schema_name
            ) and inspector.has_table(
                case_fields_service.sanitized_table_name,
                schema=case_fields_service.schema_name,
            )

        exists = await conn.run_sync(check_exists)
        assert exists is True

    async def test_delete_all_reserved_fields_raises(
        self, case_fields_service: CaseFieldsService
    ) -> None:
        """Test that all reserved fields cannot be deleted."""
        for reserved_field in case_fields_service._reserved_columns:
            with pytest.raises(
                ValueError, match=f"Field {reserved_field} is a reserved"
            ):
                await case_fields_service.delete_field(reserved_field)

    async def test_delete_field_removes_from_schema(
        self, case_fields_service: CaseFieldsService, session: AsyncSession
    ) -> None:
        """Test that delete_field removes the field from schema."""
        # Initialize workspace and create definition with schema
        await case_fields_service.initialize_workspace_schema()
        definition = CaseFields(
            workspace_id=case_fields_service.workspace_id,
            schema={
                "field_to_delete": {"type": "TEXT"},
                "field_to_keep": {"type": "INTEGER"},
            },
        )
        session.add(definition)
        await session.flush()

        # Delete the field
        with patch.object(
            case_fields_service.editor, "delete_column"
        ) as mock_delete_column:
            await case_fields_service.delete_field("field_to_delete")
            mock_delete_column.assert_called_once_with("field_to_delete")

        # Verify schema was updated
        await session.refresh(definition)
        assert "field_to_delete" not in definition.schema
        assert "field_to_keep" in definition.schema
