from typing import Any

import pytest
from pydantic import TypeAdapter, ValidationError

from tracecat.query.filters import (
    MAX_FILTER_CONDITIONS,
    MAX_FILTER_VALUES,
    Filter,
)

FILTER_ADAPTER = TypeAdapter(Filter)


def _condition(index: int = 0) -> dict[str, Any]:
    return {"field": f"field_{index}", "op": "eq", "value": "value"}


def _nested_not(depth: int) -> dict[str, Any]:
    node = _condition()
    for _ in range(depth - 1):
        node = {"not": node}
    return node


@pytest.mark.parametrize(
    "payload",
    [
        {
            "field": "status",
            "op": "eq",
            "value": "open",
            "and": [_condition()],
        },
        {"and": []},
        {"not": [_condition()]},
        {"field": "status", "op": "eq", "value": "open", "unexpected": True},
        {},
    ],
)
def test_filter_rejects_discriminator_edge_shapes(payload: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        FILTER_ADAPTER.validate_python(payload)


def test_filter_rejects_tree_over_maximum_depth() -> None:
    with pytest.raises(ValidationError, match="maximum depth 4"):
        FILTER_ADAPTER.validate_python(_nested_not(5))


def test_filter_rejects_tree_over_maximum_condition_count() -> None:
    with pytest.raises(ValidationError, match="maximum condition count 50"):
        FILTER_ADAPTER.validate_python(
            {"and": [_condition(index) for index in range(MAX_FILTER_CONDITIONS + 1)]}
        )


def test_filter_rejects_single_condition_over_maximum_value_count() -> None:
    with pytest.raises(ValidationError, match="maximum value count 1000"):
        FILTER_ADAPTER.validate_python(
            {
                "field": "status",
                "op": "in",
                "value": list(range(MAX_FILTER_VALUES + 1)),
            }
        )


def test_filter_rejects_combined_tree_over_maximum_value_count() -> None:
    with pytest.raises(ValidationError, match="maximum value count 1000"):
        FILTER_ADAPTER.validate_python(
            {
                "and": [
                    {"field": "first", "op": "in", "value": list(range(501))},
                    {"field": "second", "op": "in", "value": list(range(500))},
                ]
            }
        )
