from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest

from tracecat.tables.enums import SqlType
from tracecat.tables.exporter import format_csv_value


@pytest.mark.parametrize(
    ("value", "sql_type", "expected"),
    [
        (None, SqlType.TEXT, ""),
        ("plain", SqlType.TEXT, "plain"),
        (Decimal("1.50"), SqlType.NUMERIC, "1.50"),
        (True, SqlType.BOOLEAN, "true"),
        (False, SqlType.BOOLEAN, "false"),
        (date(2024, 1, 2), SqlType.DATE, "2024-01-02"),
        (
            datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC),
            SqlType.TIMESTAMPTZ,
            "2024-01-02T03:04:05+00:00",
        ),
        ({"a": [1, "two"]}, SqlType.JSONB, '{"a":[1,"two"]}'),
        (["a", "b"], SqlType.MULTI_SELECT, '["a","b"]'),
        ({"big": 2**70}, SqlType.JSONB, '{"big":1180591620717411303424}'),
    ],
)
def test_format_csv_value(value: Any, sql_type: SqlType, expected: str) -> None:
    assert format_csv_value(value, sql_type) == expected
