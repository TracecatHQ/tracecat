from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from tracecat.cases.query import (
    CaseFieldResolver,
)
from tracecat.db.models import Case
from tracecat.exceptions import TracecatValidationError
from tracecat.query.compiler import compile_filter
from tracecat.query.filters import Condition, Filter, FilterOp
from tracecat.tables.enums import SqlType

WORKSPACE_ID = UUID("00000000-0000-4000-8000-000000000001")


def _schema(**fields: str | Mapping[str, object]) -> dict[str, object]:
    return {
        name: {"type": definition} if isinstance(definition, str) else dict(definition)
        for name, definition in fields.items()
    }


def _resolver(**fields: str | Mapping[str, object]) -> CaseFieldResolver:
    return CaseFieldResolver(WORKSPACE_ID, _schema(**fields))


def _compile(
    condition: Filter,
    resolver: CaseFieldResolver,
    *,
    literal_binds: bool = False,
) -> tuple[str, Mapping[str, Any]]:
    predicate = compile_filter(condition, resolver)
    statement = sa.select(Case.id).where(predicate)
    compiled = statement.compile(
        dialect=postgresql.dialect(),
        compile_kwargs={"literal_binds": literal_binds},
    )
    return str(compiled), compiled.params


@pytest.mark.parametrize("field", ["status", "priority", "severity"])
@pytest.mark.parametrize("value", ["HIGH", "not_a_member"])
def test_invalid_enum_values_are_rejected(field: str, value: str) -> None:
    with pytest.raises(TracecatValidationError, match=field):
        compile_filter(
            Condition(field=field, op=FilterOp.EQ, value=value),
            _resolver(),
        )


@pytest.mark.parametrize(
    "op",
    [FilterOp.GT, FilterOp.GTE, FilterOp.LT, FilterOp.LTE],
)
def test_status_rejects_range_operations(op: FilterOp) -> None:
    with pytest.raises(TracecatValidationError, match="status"):
        compile_filter(
            Condition(field="status", op=op, value="new"),
            _resolver(),
        )


@pytest.mark.parametrize("sql_type", [SqlType.JSONB, SqlType.MULTI_SELECT])
def test_rejects_unsupported_custom_field_types(sql_type: SqlType) -> None:
    resolver = _resolver(custom=sql_type.value)

    with pytest.raises(TracecatValidationError) as filter_error:
        resolver.resolve("fields.custom")
    with pytest.raises(TracecatValidationError) as aggregation_error:
        resolver.resolve_aggregation("fields.custom")

    assert "custom" in str(filter_error.value)
    assert sql_type.value in str(filter_error.value)
    assert "custom" in str(aggregation_error.value)
    assert sql_type.value in str(aggregation_error.value)


def test_unknown_custom_field_is_unresolvable_without_physical_table_access() -> None:
    resolver = _resolver()

    assert resolver.resolve("fields.missing") is None
    assert resolver.resolve_aggregation("fields.missing") is None
    with pytest.raises(TracecatValidationError, match="fields.missing"):
        compile_filter(
            Condition(field="fields.missing", op=FilterOp.EQ, value="x"),
            resolver,
        )


@pytest.mark.parametrize(
    "field",
    [
        "fields.",
        "fields.case_id",
        "fields.created_at",
        "fields.__tc_workspace_id",
        'fields."; drop table case_fields; --',
        "fields.a.b",
        "field.custom",
    ],
)
def test_invalid_or_reserved_custom_field_addresses_are_unresolvable(
    field: str,
) -> None:
    assert _resolver(custom=SqlType.TEXT.value).resolve(field) is None


@pytest.mark.parametrize(
    "field_schema",
    [
        {"field": "TEXT"},
        {"field": {}},
        {"field": {"type": "BLOB"}},
        {"field": {"type": "TEXT", "kind": "RICH_TEXT"}},
        {"case_id": {"type": "TEXT"}},
        {'bad"name': {"type": "TEXT"}},
    ],
)
def test_rejects_invalid_stored_custom_field_schema(
    field_schema: Mapping[str, object],
) -> None:
    with pytest.raises(TracecatValidationError, match="field|case_id|bad"):
        CaseFieldResolver(WORKSPACE_ID, field_schema)


@pytest.mark.parametrize(
    "definition",
    [
        {"type": SqlType.TEXT.value, "kind": "URL"},
        {"type": SqlType.JSONB.value, "kind": "LONG_TEXT"},
    ],
)
def test_rejects_invalid_kind_storage_pair(definition: Mapping[str, object]) -> None:
    resolver = _resolver(custom=definition)

    with pytest.raises(TracecatValidationError, match="custom"):
        resolver.resolve("fields.custom")


@pytest.mark.parametrize(
    "op", [FilterOp.EQ, FilterOp.NE, FilterOp.NOT_IN, FilterOp.GT, FilterOp.STARTS_WITH]
)
def test_tags_reject_non_membership_operations(op: FilterOp) -> None:
    with pytest.raises(TracecatValidationError, match="not allowed"):
        _compile(Condition(field="tags", op=op, value="urgent"), _resolver())
