"""Filters of ``table`` triggers, stored with user columns named by ID.

A trigger's filter is written against column names, like a table query
(``tracecat.query.filters``). It is stored with each user column replaced by
the column's ID, and system columns (``created_at``, ``updated_at``) kept by
name. So a renamed column stays matched, and a dropped column can never match
another column created later under the same name: its ID is gone, and the
stored filter no longer compiles.

Whatever evaluates a stored filter against rows must call
``compile_stored_filter`` and skip the trigger when it raises, so a filter
broken by a column change matches nothing.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import TypeAdapter
from sqlalchemy.sql.elements import ColumnElement

from tracecat.db.models import TableColumn
from tracecat.exceptions import TracecatValidationError
from tracecat.query.compiler import compile_filter
from tracecat.query.filters import AndClause, Condition, Filter, NotClause, OrClause
from tracecat.tables.query import TableFieldResolver

_FILTER = TypeAdapter[Filter](Filter)


@dataclass(frozen=True, slots=True)
class ReadFilter:
    """A stored filter as the API shows it."""

    filter: Filter
    """Columns named by their current name; a dropped column by its old ID."""
    error: str | None
    """Why the filter no longer compiles against the table, or None."""


def store_filter(node: Filter, columns: Sequence[TableColumn]) -> dict[str, Any]:
    """Validate a filter against a table's columns and turn it into its stored form.

    Raises:
        TracecatValidationError: If a field is not a filterable column of the
            table, or an operation or value does not fit the column's type.
    """
    resolver = TableFieldResolver(columns)
    compile_filter(node, resolver)

    def to_id(field: str) -> str:
        column = resolver.column_for(field)
        return str(column.id) if column is not None else field

    return _dump(_rename(node, to_id))


def read_filter(stored: dict[str, Any], columns: Sequence[TableColumn]) -> ReadFilter:
    """Show a stored filter with the table's current column names.

    A column that was dropped keeps its ID in the field, and ``error`` says
    the trigger matches nothing until its filter is replaced. So does a
    filter that no longer fits a column's type.
    """
    names = {str(column.id): column.name for column in columns}
    missing: list[str] = []

    def to_name(field: str) -> str:
        if not _is_column_id(field):
            return field
        if (name := names.get(field)) is None:
            missing.append(field)
            return field
        return name

    named = _rename(_FILTER.validate_python(stored), to_name)
    if missing:
        return ReadFilter(
            filter=named,
            error="The filter uses a deleted column, so the trigger matches no"
            " rows. Replace the filter to fix it.",
        )
    try:
        compile_filter(named, TableFieldResolver(columns))
    except TracecatValidationError as e:
        return ReadFilter(filter=named, error=f"{e} The trigger matches no rows.")
    return ReadFilter(filter=named, error=None)


def compile_stored_filter(
    stored: dict[str, Any], columns: Sequence[TableColumn]
) -> ColumnElement[bool]:
    """Compile a stored filter into a predicate over the table's physical columns.

    Raises:
        TracecatValidationError: If the filter names a dropped column, or no
            longer fits a column's type. The trigger must then match nothing.
    """
    read = read_filter(stored, columns)
    if read.error is not None:
        raise TracecatValidationError(read.error)
    return compile_filter(read.filter, TableFieldResolver(columns))


def _is_column_id(field: str) -> bool:
    try:
        uuid.UUID(field)
    except ValueError:
        return False
    return True


def _rename(node: Filter, rename: Callable[[str], str]) -> Filter:
    """A copy of the tree with every condition's field passed through ``rename``."""
    match node:
        case Condition(field=field):
            return node.model_copy(update={"field": rename(field)})
        case AndClause(and_=children):
            return node.model_copy(
                update={"and_": [_rename(child, rename) for child in children]}
            )
        case OrClause(or_=children):
            return node.model_copy(
                update={"or_": [_rename(child, rename) for child in children]}
            )
        case NotClause(not_=child):
            return node.model_copy(update={"not_": _rename(child, rename)})


def _dump(node: Filter) -> dict[str, Any]:
    return _FILTER.dump_python(node, mode="json", by_alias=True)
