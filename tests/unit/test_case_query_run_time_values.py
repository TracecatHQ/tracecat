"""Relative time windows, "me", and creator filters on the case query contract."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, time

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from tracecat.cases.search_adapters import (
    CurrentUserRequiredError,
    legacy_case_filters,
    resolve_user_refs,
)
from tracecat.cases.search_schemas import (
    CaseQuery,
    RelativeTimeUnit,
    RelativeTimeWindow,
    TimeOfDayWindow,
)
from tracecat.cases.search_service import relative_window_start, time_of_day_predicate
from tracecat.db.models import Case
from tracecat.query.filters import Condition, FilterOp, NotClause, OrClause

NOW = datetime(2026, 3, 31, 12, 30, tzinfo=UTC)


@pytest.mark.parametrize(
    ("amount", "unit", "expected"),
    [
        (6, RelativeTimeUnit.HOUR, "6 hour"),
        (30, RelativeTimeUnit.DAY, "30 day"),
        (2, RelativeTimeUnit.WEEK, "2 week"),
        (1, RelativeTimeUnit.MONTH, "1 month"),
    ],
)
def test_relative_window_resolves_in_sql_with_fixed_binds(
    amount: int, unit: RelativeTimeUnit, expected: str
) -> None:
    """The window becomes now() - interval, so the bind value is the same on
    every page and the pagination cursor fingerprint matches."""
    expression = relative_window_start(RelativeTimeWindow(amount=amount, unit=unit))
    compiled = expression.compile(dialect=postgresql.dialect())

    assert "now() - CAST(" in str(compiled)
    assert "AS INTERVAL)" in str(compiled)
    assert list(compiled.params.values()) == [expected]


@pytest.mark.parametrize("amount", [0, -1, 1001])
def test_relative_window_rejects_out_of_range_amounts(amount: int) -> None:
    with pytest.raises(ValidationError):
        RelativeTimeWindow(amount=amount, unit=RelativeTimeUnit.DAY)


@pytest.mark.parametrize(
    "payload",
    [
        {"created_within": {"amount": 1, "unit": "day"}, "start_time": NOW},
        {"created_within": {"amount": 1, "unit": "day"}, "end_time": NOW},
        {"updated_within": {"amount": 1, "unit": "day"}, "updated_after": NOW},
        {"updated_within": {"amount": 1, "unit": "day"}, "updated_before": NOW},
    ],
)
def test_query_rejects_window_combined_with_fixed_bounds(
    payload: dict[str, object],
) -> None:
    with pytest.raises(ValidationError, match="cannot be combined"):
        CaseQuery.model_validate(payload)


def test_query_accepts_me_for_assignee_and_creator() -> None:
    query = CaseQuery.model_validate(
        {"assignee_id": ["me", "unassigned"], "created_by": ["me"]}
    )

    assert query.assignee_id == ["me", "unassigned"]
    assert query.created_by == ["me"]


def test_resolve_user_refs_replaces_me_and_drops_sentinels() -> None:
    user_id = uuid.uuid4()
    other = uuid.uuid4()

    resolved = resolve_user_refs(["me", other, "unassigned", user_id], user_id=user_id)

    assert resolved == [user_id, other]


def test_resolve_user_refs_without_user_fails_with_typed_error() -> None:
    with pytest.raises(CurrentUserRequiredError) as exc_info:
        resolve_user_refs(["me"], user_id=None)

    assert exc_info.value.code == "current_user_required"


def test_resolve_user_refs_without_me_needs_no_user() -> None:
    other = uuid.uuid4()

    assert resolve_user_refs([other], user_id=None) == [other]


def test_creator_ids_become_a_created_by_condition() -> None:
    creator = uuid.uuid4()

    tree = legacy_case_filters(creator_ids=[creator, creator])

    assert tree == Condition(field="created_by", op=FilterOp.IN, value=[creator])


def test_time_of_day_window_validation() -> None:
    window = TimeOfDayWindow.model_validate(
        {"start": "09:00", "end": "17:00", "timezone": "America/New_York"}
    )
    assert window.start == time(9, 0)
    assert window.end == time(17, 0)
    assert window.timezone == "America/New_York"

    with pytest.raises(ValidationError, match="start and end must differ"):
        TimeOfDayWindow.model_validate({"start": "09:00", "end": "09:00"})

    with pytest.raises(ValidationError, match="unknown IANA timezone"):
        TimeOfDayWindow.model_validate(
            {"start": "09:00", "end": "17:00", "timezone": "Mars/Olympus"}
        )

    with pytest.raises(ValidationError, match="timezone offset"):
        TimeOfDayWindow.model_validate({"start": "09:00Z", "end": "17:00"})


def test_time_of_day_predicate_compiles_daytime_and_overnight_windows() -> None:
    daytime = time_of_day_predicate(
        Case.created_at.expression,
        TimeOfDayWindow(start=time(9, 0), end=time(17, 0), timezone="America/New_York"),
    ).compile(dialect=postgresql.dialect())
    daytime_sql = str(daytime)
    assert "timezone(" in daytime_sql
    assert "AS TIME WITHOUT TIME ZONE)" in daytime_sql
    assert " AND " in daytime_sql
    assert "America/New_York" in daytime.params.values()

    overnight = time_of_day_predicate(
        Case.created_at.expression,
        TimeOfDayWindow(start=time(17, 0), end=time(9, 0), timezone="UTC"),
    ).compile(dialect=postgresql.dialect())
    assert " OR " in str(overnight)


def test_exclude_filters_preserve_null_and_unassigned_semantics() -> None:
    user_id = uuid.uuid4()

    # Excluding a user keeps unassigned cases.
    assert legacy_case_filters(
        exclude_assignee_ids=[user_id]
    ) == OrClause.model_validate(
        {
            "or": [
                Condition(field="assignee_id", op=FilterOp.NOT_IN, value=[user_id]),
                Condition(field="assignee_id", op=FilterOp.IS_NULL),
            ]
        }
    )

    # Excluding unassigned alone matches only assigned cases.
    assert legacy_case_filters(exclude_unassigned=True) == NotClause.model_validate(
        {"not": Condition(field="assignee_id", op=FilterOp.IS_NULL)}
    )

    # Excluding both a user and unassigned excludes NULLs as well.
    assert legacy_case_filters(
        exclude_assignee_ids=[user_id], exclude_unassigned=True
    ) == Condition(field="assignee_id", op=FilterOp.NOT_IN, value=[user_id])

    # Excluding tags uses NOT (tags IN ...), which keeps untagged cases.
    assert legacy_case_filters(exclude_tag_refs=["spam", "spam"]) == (
        NotClause.model_validate(
            {"not": Condition(field="tags", op=FilterOp.IN, value=["spam"])}
        )
    )

    # Excluding dropdown options keeps unset dropdowns.
    assert legacy_case_filters(
        exclude_dropdown_filters={"region": ["us_east"]}
    ) == OrClause.model_validate(
        {
            "or": [
                Condition(
                    field="dropdowns.region",
                    op=FilterOp.NOT_IN,
                    value=["us_east"],
                ),
                Condition(field="dropdowns.region", op=FilterOp.IS_NULL),
            ]
        }
    )
