import uuid
from collections.abc import Iterator
from decimal import Decimal
from typing import Any, cast
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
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
from tracecat.cases.service import CaseFieldsService, _sort_case_field_definitions
from tracecat.custom_fields.types import CustomFieldColumn
from tracecat.db.models import Case
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.managed_resources.guard import ManagedResourceLockedError
from tracecat.tables.enums import SqlType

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

    async def test_sort_case_field_definitions_preserves_default_and_orders_positions(
        self,
    ) -> None:
        """Reserved stay first, positioned sort ascending, unpositioned keep table order."""

        def _make(
            name: str, *, reserved: bool = False, position: int | None = None
        ) -> CaseFieldReadMinimal:
            return CaseFieldReadMinimal(
                id=name,
                name=name,
                display_name=name,
                type=CaseFieldReadType.TEXT,
                description="",
                nullable=True,
                default=None,
                reserved=reserved,
                position=position,
            )

        fields = [
            _make("id", reserved=True),
            _make("case_id", reserved=True),
            _make("unpos_first"),
            _make("pos_ten", position=10),
            _make("pos_zero_a", position=0),
            _make("unpos_second"),
            _make("pos_neg", position=-5),
            _make("pos_zero_b", position=0),
        ]

        ordered = _sort_case_field_definitions(fields)
        assert [f.id for f in ordered] == [
            "id",
            "case_id",
            "pos_neg",
            "pos_zero_a",
            "pos_zero_b",
            "pos_ten",
            "unpos_first",
            "unpos_second",
        ]

        # When no custom field has a position, original table order is preserved.
        unpositioned = [
            _make("id", reserved=True),
            _make("alpha"),
            _make("beta"),
            _make("gamma"),
        ]
        assert [f.id for f in _sort_case_field_definitions(unpositioned)] == [
            "id",
            "alpha",
            "beta",
            "gamma",
        ]

    async def test_create_update_and_clear_field_position(
        self, case_fields_service: CaseFieldsService, test_case: Case
    ) -> None:
        """Field position is persisted on create, preserved/updated/cleared on update, and applied to reads."""
        await case_fields_service.create_field(
            CaseFieldCreate(
                name="field_first_created",
                display_name="First Created",
                type=SqlType.TEXT,
            )
        )
        await case_fields_service.create_field(
            CaseFieldCreate(
                name="field_pos_two",
                display_name="Position Two",
                type=SqlType.TEXT,
                position=2,
            )
        )
        await case_fields_service.create_field(
            CaseFieldCreate(
                name="field_pos_zero",
                display_name="Position Zero",
                type=SqlType.TEXT,
                position=0,
            )
        )

        defs = [
            f
            for f in await case_fields_service.list_field_definitions()
            if not f.reserved
        ]
        assert [(f.id, f.position) for f in defs] == [
            ("field_pos_zero", 0),
            ("field_pos_two", 2),
            ("field_first_created", None),
        ]

        # read_fields on a case returns fields in the same sorted order.
        case_fields = [
            f
            for f in await case_fields_service.read_fields(test_case)
            if not f.reserved
        ]
        assert [(f.id, f.position) for f in case_fields] == [
            ("field_pos_zero", 0),
            ("field_pos_two", 2),
            ("field_first_created", None),
        ]

        # Updating display_name without specifying position keeps existing position.
        await case_fields_service.update_field(
            "field_pos_two",
            CaseFieldUpdate(display_name="Position Two Renamed"),
        )
        defs = [
            f
            for f in await case_fields_service.list_field_definitions()
            if not f.reserved
        ]
        assert [(f.id, f.position) for f in defs] == [
            ("field_pos_zero", 0),
            ("field_pos_two", 2),
            ("field_first_created", None),
        ]

        # Explicitly setting position=None clears it so the field falls back to table order.
        await case_fields_service.update_field(
            "field_pos_zero",
            CaseFieldUpdate(position=None),
        )
        defs = [
            f
            for f in await case_fields_service.list_field_definitions()
            if not f.reserved
        ]
        assert [(f.id, f.position) for f in defs] == [
            ("field_pos_two", 2),
            ("field_first_created", None),
            ("field_pos_zero", None),
        ]

    async def test_reorder_fields_assigns_contiguous_positions_and_validates(
        self, case_fields_service: CaseFieldsService
    ) -> None:
        """reorder_fields assigns 0..N-1 positions, appends unlisted custom fields, and validates inputs."""
        for name in ("alpha", "beta", "gamma"):
            await case_fields_service.create_field(
                CaseFieldCreate(
                    name=name,
                    display_name=name.title(),
                    type=SqlType.TEXT,
                )
            )

        # Partial reorder puts listed fields first, unlisted follow in existing order.
        reordered = [
            f
            for f in await case_fields_service.reorder_fields(["gamma", "alpha"])
            if not f.reserved
        ]
        assert [(f.id, f.position) for f in reordered] == [
            ("gamma", 0),
            ("alpha", 1),
            ("beta", 2),
        ]

        # Full reorder updates contiguous positions.
        reordered = [
            f
            for f in await case_fields_service.reorder_fields(
                ["beta", "gamma", "alpha"]
            )
            if not f.reserved
        ]
        assert [(f.id, f.position) for f in reordered] == [
            ("beta", 0),
            ("gamma", 1),
            ("alpha", 2),
        ]

        # Validation: empty list, duplicates, reserved fields, unknown fields.
        with pytest.raises(TracecatValidationError, match="At least one field ID"):
            await case_fields_service.reorder_fields([])

        with pytest.raises(TracecatValidationError, match="Duplicate field IDs"):
            await case_fields_service.reorder_fields(["alpha", "alpha"])

        with pytest.raises(TracecatValidationError, match="reserved field"):
            await case_fields_service.reorder_fields(["id"])

        with pytest.raises(TracecatValidationError, match="Unknown case field"):
            await case_fields_service.reorder_fields(["does_not_exist"])

    async def test_reorder_fields_keeps_trailing_unpositioned_managed_field_unlocked(
        self, case_fields_service: CaseFieldsService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Swapping local fields before an unpositioned managed field does not mutate or reject it."""
        for name in ("local_a", "local_b", "managed_tail", "local_after_managed"):
            await case_fields_service.create_field(
                CaseFieldCreate(
                    name=name,
                    display_name=name.title(),
                    type=SqlType.TEXT,
                )
            )

        async def _check_unmanaged(field_id: str) -> None:
            if field_id == "managed_tail":
                raise ManagedResourceLockedError("case_field", uuid.uuid4())

        monkeypatch.setattr(
            case_fields_service, "_ensure_field_unmanaged", _check_unmanaged
        )

        # Swapping local_a and local_b leaves managed_tail (and the trailing
        # unpositioned local field after it) in their original slots.
        reordered = [
            f
            for f in await case_fields_service.reorder_fields(
                ["local_b", "local_a", "managed_tail", "local_after_managed"]
            )
            if not f.reserved
        ]
        assert [(f.id, f.position) for f in reordered] == [
            ("local_b", 0),
            ("local_a", 1),
            ("managed_tail", None),
            ("local_after_managed", None),
        ]

        # Moving managed_tail out of its trailing slot is still rejected.
        with pytest.raises(ManagedResourceLockedError):
            await case_fields_service.reorder_fields(
                ["managed_tail", "local_b", "local_a", "local_after_managed"]
            )
