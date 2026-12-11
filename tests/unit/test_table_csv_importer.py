"""Unit tests for the CSVImporter class."""

from collections.abc import Mapping
from typing import cast
from uuid import uuid4

import pytest

from tracecat.db.models import TableColumn
from tracecat.exceptions import TracecatImportError
from tracecat.tables.enums import SqlType
from tracecat.tables.importer import CSVImporter, CSVSchemaInferer


@pytest.fixture
def table_columns() -> list[TableColumn]:
    """Fixture to create sample table columns for testing."""
    table_id = uuid4()
    return [
        TableColumn(
            id=uuid4(),
            table_id=table_id,
            name="name",
            type=SqlType.TEXT,
            nullable=True,
            default=None,
        ),
        TableColumn(
            id=uuid4(),
            table_id=table_id,
            name="age",
            type=SqlType.INTEGER,
            nullable=True,
            default=None,
        ),
        TableColumn(
            id=uuid4(),
            table_id=table_id,
            name="active",
            type=SqlType.BOOLEAN,
            nullable=True,
            default=None,
        ),
        TableColumn(
            id=uuid4(),
            table_id=table_id,
            name="score",
            type=SqlType.NUMERIC,
            nullable=True,
            default=None,
        ),
    ]


@pytest.fixture
def csv_importer(table_columns: list[TableColumn]) -> CSVImporter:
    """Fixture to create a CSVImporter instance."""
    return CSVImporter(table_columns=table_columns)


class TestCSVImporter:
    """Test suite for CSVImporter class."""

    @pytest.mark.parametrize(
        ("value", "sql_type"),
        [
            ("12.34", SqlType.INTEGER),
            ("abc", SqlType.NUMERIC),
            ("invalid", SqlType.BOOLEAN),
        ],
    )
    def test_convert_value_rejects_invalid(
        self, csv_importer: CSVImporter, value: str, sql_type: SqlType
    ) -> None:
        with pytest.raises(
            TypeError, match=f"Cannot convert value '{value}' to SqlType {sql_type}"
        ):
            csv_importer.convert_value(value, sql_type)

    def test_map_row(self, csv_importer: CSVImporter) -> None:
        """Test mapping CSV rows to table columns."""
        csv_row = {
            "csv_name": "John Doe",
            "csv_age": "30",
            "csv_active": "true",
            "csv_score": "95.5",
            "extra_col": "ignored",
        }

        column_mapping = {
            "csv_name": "name",
            "csv_age": "age",
            "csv_active": "active",
            "csv_score": "score",
            "extra_col": "skip",
        }

        mapped_row = csv_importer.map_row(csv_row, column_mapping)

        assert mapped_row == {
            "name": "John Doe",
            "age": 30,
            "active": True,
            "score": 95.5,
        }

    def test_map_row_with_empty_values(self, csv_importer: CSVImporter) -> None:
        """Test mapping CSV rows with empty values."""
        csv_row = {
            "csv_name": "",
            "csv_age": "",
            "csv_active": "",
            "csv_score": "",
        }

        column_mapping = {
            "csv_name": "name",
            "csv_age": "age",
            "csv_active": "active",
            "csv_score": "score",
        }

        mapped_row = csv_importer.map_row(csv_row, column_mapping)

        assert mapped_row == {
            "name": "",
            "age": None,
            "active": None,
            "score": None,
        }

    def test_map_row_with_bom_prefixed_header(self, csv_importer: CSVImporter) -> None:
        """Test mapping still works when the first CSV header contains a BOM."""
        csv_row = {
            "\ufeffcsv_name": "John Doe",
            "csv_age": "30",
        }
        column_mapping = {
            "csv_name": "name",
            "csv_age": "age",
        }

        mapped_row = csv_importer.map_row(csv_row, column_mapping, row_number=2)

        assert mapped_row == {
            "name": "John Doe",
            "age": 30,
        }

    def test_map_row_with_missing_csv_header_raises(
        self, csv_importer: CSVImporter
    ) -> None:
        """Test missing CSV headers raise a user-friendly import error."""
        csv_row = {"csv_age": "30"}
        column_mapping = {
            "csv_name": "name",
            "csv_age": "age",
        }

        with pytest.raises(
            TracecatImportError,
            match=(
                "Mapped CSV column 'csv_name' was not found in file headers"
                " at CSV row 2"
            ),
        ):
            csv_importer.map_row(csv_row, column_mapping, row_number=2)

    def test_map_row_with_null_byte_raises(self, csv_importer: CSVImporter) -> None:
        """Test null bytes in CSV content raise a user-friendly import error."""
        csv_row = {
            "csv_name": "bad\x00value",
            "csv_age": "30",
        }
        column_mapping = {
            "csv_name": "name",
            "csv_age": "age",
        }

        with pytest.raises(
            TracecatImportError,
            match="Invalid null byte in column 'name' at CSV row 2",
        ):
            csv_importer.map_row(csv_row, column_mapping, row_number=2)

    def test_map_row_ignores_none_restkey(self, csv_importer: CSVImporter) -> None:
        """Test malformed rows with DictReader restkey entries do not crash mapping."""
        raw_row: dict[str | None, str | list[str]] = {
            "csv_name": "John Doe",
            "csv_age": "30",
            None: ["extra", "values"],
        }
        csv_row = cast(Mapping[str, str | None], raw_row)
        column_mapping = {
            "csv_name": "name",
            "csv_age": "age",
        }

        mapped_row = csv_importer.map_row(csv_row, column_mapping, row_number=2)

        assert mapped_row == {
            "name": "John Doe",
            "age": 30,
        }


class TestCSVSchemaInferer:
    """Tests for CSV schema inference utilities."""

    def test_infers_types_and_names(self) -> None:
        """Ensure types and sanitised names are derived correctly."""
        headers = [
            "Name",
            "Age",
            "Active",
            "Score",
            "Joined",
            "Identifier",
            "Metadata",
        ]
        uuid_value = str(uuid4())
        rows = [
            {
                "Name": "Alice",
                "Age": "30",
                "Active": "true",
                "Score": "88.5",
                "Joined": "2024-01-01T12:30:00Z",
                "Identifier": uuid_value,
                "Metadata": '{"team": "alpha"}',
            },
            {
                "Name": "Bob",
                "Age": "41",
                "Active": "false",
                "Score": "70",
                "Joined": "2024-02-11",
                "Identifier": uuid_value,
                "Metadata": '{"team": "beta"}',
            },
        ]

        inferer = CSVSchemaInferer.initialise(headers)
        for row in rows:
            inferer.observe(row)
        columns = inferer.result()

        assert [column.name for column in columns] == [
            "name",
            "age",
            "active",
            "score",
            "joined",
            "identifier",
            "metadata",
        ]
        type_map = {column.name: column.type for column in columns}
        assert type_map["name"] is SqlType.TEXT
        assert type_map["age"] is SqlType.INTEGER
        assert type_map["active"] is SqlType.BOOLEAN
        assert type_map["score"] is SqlType.NUMERIC
        assert type_map["joined"] is SqlType.TIMESTAMPTZ
        assert type_map["identifier"] is SqlType.TEXT
        assert type_map["metadata"] is SqlType.JSONB

    def test_handles_duplicate_and_invalid_headers(self) -> None:
        """Ensure duplicate and invalid headers are auto-fixed."""
        headers = ["First Name", "123count", ""]
        rows = [
            {
                "First Name": "Alice",
                "123count": "5",
                "": "",
            }
        ]

        inferer = CSVSchemaInferer.initialise(headers)
        for row in rows:
            inferer.observe(row)
        columns = inferer.result()

        assert [column.name for column in columns] == [
            "firstname",
            "col_2_123count",
            "col_3",
        ]
        mapping = inferer.column_mapping
        assert mapping["First Name"] == "firstname"
        assert mapping["123count"] == "col_2_123count"
        assert mapping[""] == "col_3"

    def test_rejects_duplicate_headers(self) -> None:
        """Duplicate CSV headers should raise an import error."""
        headers = ["Name", "Age", "Name"]
        with pytest.raises(TracecatImportError, match="Duplicate columns: Name"):
            CSVSchemaInferer.initialise(headers)

    def test_rejects_blank_duplicate_headers(self) -> None:
        headers = ["", " ", ""]
        with pytest.raises(TracecatImportError, match="Duplicate columns: <empty>"):
            CSVSchemaInferer.initialise(headers)
