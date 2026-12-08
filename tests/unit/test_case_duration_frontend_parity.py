"""The duration builder's copies of the backend's change-field lists match."""

import re
from pathlib import Path

import pytest

from tracecat.cases.constants import (
    CREATED_LINE_FIXED_FIELDS,
    FIXED_CHANGE_FIELDS,
    TASK_CHANGE_ATTRIBUTES,
    TASK_CREATED_LINE_ATTRIBUTES,
)

_FRONTEND_FIELDS = (
    Path(__file__).resolve().parents[2]
    / "frontend/src/components/cases/case-duration-fields.ts"
)


def _frontend_list(name: str) -> set[str]:
    """The string items of one array constant in the frontend field module."""
    source = _FRONTEND_FIELDS.read_text()
    match = re.search(rf"const {name}\b[^=]*=\s*\[(.*?)\]", source, re.DOTALL)
    assert match, f"{name} not found in {_FRONTEND_FIELDS}"
    return set(re.findall(r'"([^"]+)"', match.group(1)))


@pytest.mark.parametrize(
    ("frontend_name", "backend"),
    [
        ("FIXED_CHANGE_FIELD_NAMES", FIXED_CHANGE_FIELDS),
        ("CREATION_VALUE_FIXED_FIELDS", CREATED_LINE_FIXED_FIELDS),
        ("TASK_CHANGE_ATTRIBUTE_NAMES", TASK_CHANGE_ATTRIBUTES),
        ("CREATION_VALUE_TASK_ATTRIBUTES", TASK_CREATED_LINE_ATTRIBUTES),
    ],
)
def test_frontend_field_lists_match_the_backend(
    frontend_name: str, backend: frozenset[str]
) -> None:
    """The duration builder mirrors these lists; a field added on one side
    only would show as unknown in the UI or be rejected by the API."""
    assert _frontend_list(frontend_name) == backend
