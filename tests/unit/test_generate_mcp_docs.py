from __future__ import annotations

import ast
from pathlib import Path

from scripts.generate_mcp_docs import (
    _clean_docstring,
    _decorator_description,
    _module_string_constants,
)
from tracecat.workflow.case_triggers.schemas import CASE_TRIGGER_EVENT_TYPES


def test_update_case_trigger_docs_include_every_subscribable_event_type() -> None:
    root = Path(__file__).resolve().parents[2]
    source = (root / "tracecat" / "mcp" / "server.py").read_text(encoding="utf-8")
    module = ast.parse(source)
    constants = _module_string_constants(module)
    tool = next(
        node
        for node in module.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "update_case_trigger"
    )

    description = _clean_docstring(_decorator_description(tool, constants))

    assert "Only the arguments you pass change" in description
    assert "{_CASE_EVENT_TYPE_VALUES_CSV}" not in description
    expected_event_types = ", ".join(
        event_type.value for event_type in CASE_TRIGGER_EVENT_TYPES
    )
    assert f"Valid `event_types` values: {expected_event_types}." in description
