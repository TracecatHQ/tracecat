"""Caps a telemetry query result before it is stored on a case."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import orjson

from tracecat.triage.constants import (
    MAX_QUERY_CELL_CHARS,
    MAX_QUERY_COLUMNS,
    MAX_QUERY_ROWS,
    MAX_QUERY_ROWS_BYTES,
)

SCALAR_COLUMN = "value"
"""Column name of a result whose records are not objects."""
_ELLIPSIS = "..."


@dataclass(frozen=True, slots=True)
class CappedQueryResult:
    """A query result cut to what is stored."""

    columns: list[str]
    rows: list[list[Any]]
    """Each row is a list of cells in ``columns`` order."""
    row_count: int
    truncated: bool


def _cell(value: object) -> tuple[Any, bool]:
    """A JSON-safe cell no longer than the cap, and whether it was cut."""
    if value is None or isinstance(value, bool | int | float):
        return value, False
    if isinstance(value, str):
        text = value
    else:
        text = orjson.dumps(value, default=str).decode()
        if len(text) <= MAX_QUERY_CELL_CHARS:
            # Small nested values stay structured.
            return orjson.loads(text), False
    if len(text) <= MAX_QUERY_CELL_CHARS:
        return text, False
    return text[: MAX_QUERY_CELL_CHARS - len(_ELLIPSIS)] + _ELLIPSIS, True


def cap_query_result(records: Sequence[object]) -> CappedQueryResult:
    """Cut a query result to the stored row, size, column and cell caps.

    Rows keep their order, so a stored row's index is its index in the
    result the query returned.
    """
    columns: list[str] = []
    seen: set[str] = set()
    truncated = len(records) > MAX_QUERY_ROWS
    for record in records[:MAX_QUERY_ROWS]:
        names = record.keys() if isinstance(record, Mapping) else (SCALAR_COLUMN,)
        for name in names:
            key = str(name)
            if key in seen:
                continue
            if len(columns) >= MAX_QUERY_COLUMNS:
                truncated = True
                break
            seen.add(key)
            columns.append(key)

    rows: list[list[Any]] = []
    size = 0
    for record in records[:MAX_QUERY_ROWS]:
        values: Mapping[Any, object] = (
            {str(key): value for key, value in record.items()}
            if isinstance(record, Mapping)
            else {SCALAR_COLUMN: record}
        )
        row: list[Any] = []
        for column in columns:
            cell, cut = _cell(values.get(column))
            truncated = truncated or cut
            row.append(cell)
        size += len(orjson.dumps(row))
        if size > MAX_QUERY_ROWS_BYTES:
            truncated = True
            break
        rows.append(row)
    return CappedQueryResult(
        columns=columns, rows=rows, row_count=len(records), truncated=truncated
    )
