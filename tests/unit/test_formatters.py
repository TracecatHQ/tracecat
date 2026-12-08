"""Tests for the formatters module."""

from collections.abc import Callable
from typing import Any

import pytest

from tracecat.expressions.formatters import (
    _format_csv,
    _format_html,
    _format_markdown,
    _format_xml,
    tabulate,
)


@pytest.fixture
def simple_data():
    """Basic test data with normalized keys."""
    return [
        {"name": "Alice", "age": 30, "city": "New York"},
        {"name": "Bob", "age": 25, "city": "Los Angeles"},
    ]


@pytest.mark.parametrize(
    "input_data",
    [
        pytest.param([], id="empty_list"),
        pytest.param([{}], id="empty_dict"),
        pytest.param([{"a": None}], id="none_value"),
    ],
)
def test_markdown_edge_cases(input_data):
    result = _format_markdown(input_data)

    if all(not item for item in input_data):
        assert result == ""
    else:
        lines = result.strip().split("\n")
        assert len(lines) >= 3
        for line in lines:
            assert line.startswith("|") and line.endswith("|")
        assert "-" in lines[1]


def test_html_escapes_special_characters():
    result = _format_html([{"content": "<script>alert('xss')</script>"}])

    assert "<script>" not in result
    assert "&lt;script&gt;" in result
    assert "&apos;" in result or "&#x27;" in result or "&#39;" in result


@pytest.mark.parametrize(
    ("format_name", "formatter"),
    [
        ("markdown", _format_markdown),
        ("html", _format_html),
        ("csv", _format_csv),
        ("xml", _format_xml),
    ],
)
def test_tabulate_dispatch(
    simple_data,
    format_name: str,
    formatter: Callable[[list[dict[str, Any]]], str],
):
    assert tabulate(simple_data, format_name) == formatter(simple_data)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
