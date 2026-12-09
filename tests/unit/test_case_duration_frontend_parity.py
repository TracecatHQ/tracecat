"""The duration builder's copies of the backend's change-field lists match."""

import re
from pathlib import Path

import pytest

from tracecat.cases.change_fields import WILDCARD_ITEMS
from tracecat.cases.constants import (
    CREATED_LINE_FIXED_FIELDS,
    FIXED_CHANGE_FIELDS,
    OCCURRENCE_EVENT_TYPES,
    TASK_CHANGE_ATTRIBUTES,
    TASK_CREATED_LINE_ATTRIBUTES,
)

_FRONTEND_CASES = Path(__file__).resolve().parents[2] / "frontend/src/components/cases"
_FRONTEND_FIELDS = _FRONTEND_CASES / "case-duration-fields.ts"
_FRONTEND_ANCHORS = _FRONTEND_CASES / "case-duration-anchors.ts"


def _frontend_list(module: Path, name: str) -> set[str]:
    """The string items of one array constant in a frontend module."""
    source = module.read_text()
    match = re.search(rf"const {name}\b[^=]*=\s*\[(.*?)\]", source, re.DOTALL)
    assert match, f"{name} not found in {module}"
    return set(re.findall(r'"([^"]+)"', match.group(1)))


@pytest.mark.parametrize(
    ("module", "frontend_name", "backend"),
    [
        (_FRONTEND_FIELDS, "FIXED_CHANGE_FIELD_NAMES", FIXED_CHANGE_FIELDS),
        (_FRONTEND_FIELDS, "CREATION_VALUE_FIXED_FIELDS", CREATED_LINE_FIXED_FIELDS),
        (_FRONTEND_FIELDS, "TASK_CHANGE_ATTRIBUTE_NAMES", TASK_CHANGE_ATTRIBUTES),
        (
            _FRONTEND_FIELDS,
            "CREATION_VALUE_TASK_ATTRIBUTES",
            TASK_CREATED_LINE_ATTRIBUTES,
        ),
        (_FRONTEND_FIELDS, "WILDCARD_CHANGE_ITEMS", frozenset(WILDCARD_ITEMS)),
        (
            _FRONTEND_ANCHORS,
            "OCCURRENCE_EVENT_TYPES",
            frozenset(event_type.value for event_type in OCCURRENCE_EVENT_TYPES),
        ),
    ],
)
def test_frontend_lists_match_the_backend(
    module: Path, frontend_name: str, backend: frozenset[str]
) -> None:
    """The duration builder mirrors these lists; an item added on one side
    only would show as unknown in the UI or be rejected by the API."""
    assert _frontend_list(module, frontend_name) == backend
