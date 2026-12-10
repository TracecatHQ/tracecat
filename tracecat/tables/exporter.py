import csv
import json
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from io import StringIO
from typing import Any

import meteorjson as orjson

from tracecat.db.models import TableColumn
from tracecat.tables.common import is_internal_column_name
from tracecat.tables.enums import SqlType

SYSTEM_COLUMN_NAMES = frozenset({"id", "created_at", "updated_at"})


def csv_export_columns(columns: Sequence[TableColumn]) -> list[TableColumn]:
    """User-defined columns written to a CSV export, in table order."""
    return [
        column
        for column in columns
        if column.name not in SYSTEM_COLUMN_NAMES
        and not is_internal_column_name(column.name)
    ]


def _dumps_json(value: Any) -> str:
    try:
        return orjson.dumps(value, default=str).decode()
    except orjson.JSONEncodeError:
        # orjson rejects integers beyond 64 bits, which JSONB can store.
        return json.dumps(value, default=str, ensure_ascii=False, separators=(",", ":"))


def format_csv_value(value: Any, sql_type: SqlType) -> str:
    """Serialize a row value so `CSVImporter` reads it back unchanged."""
    if value is None:
        return ""
    match sql_type:
        case SqlType.JSONB | SqlType.MULTI_SELECT:
            return _dumps_json(value)
        case SqlType.BOOLEAN:
            return "true" if value else "false"
        case SqlType.DATE | SqlType.TIMESTAMPTZ if isinstance(value, date | datetime):
            return value.isoformat()
        case _:
            return str(value)


class CSVExporter:
    """Write table rows as CSV text chunks."""

    def __init__(self, columns: Sequence[TableColumn]) -> None:
        self.columns = csv_export_columns(columns)
        self._types = [SqlType(column.type) for column in self.columns]
        self._buffer = StringIO()
        self._writer = csv.writer(self._buffer)

    def header(self) -> str:
        """Return the CSV header line."""
        self._writer.writerow([column.name for column in self.columns])
        return self._flush()

    def rows(self, rows: Sequence[Mapping[str, Any]]) -> str:
        """Return CSV lines for a batch of rows."""
        for row in rows:
            self._writer.writerow(
                [
                    format_csv_value(row.get(column.name), sql_type)
                    for column, sql_type in zip(self.columns, self._types, strict=True)
                ]
            )
        return self._flush()

    def _flush(self) -> str:
        text = self._buffer.getvalue()
        self._buffer.seek(0)
        self._buffer.truncate(0)
        return text
