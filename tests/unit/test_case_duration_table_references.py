"""No application code reads or writes the ``case_duration`` table.

Durations are computed from case events when read. The table is kept only
until a later migration drops it. Outside the ORM model, no code may name its
ORM class, or the table in SQL text (after a keyword such as ``FROM``) or in a
``table()`` call. A bare ``"case_duration"`` string is not flagged: it is
also the workspace sync resource type, and the tenant RLS table registry
lists the table by that name.
"""

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCANNED = (ROOT / "tracecat", ROOT / "packages")
ALLOWED = frozenset(
    {
        # The ORM model, kept until the table is dropped.
        ROOT / "tracecat" / "db" / "models.py",
    }
)

ORM_CLASS = "CaseDuration"
TABLE = "case_duration"
# A table reference in SQL text: the table name, optionally schema-qualified,
# right after a keyword that takes one. The keyword is what skips the
# ``case_duration`` workspace sync resource type; ``\b`` skips
# ``case_duration_definition``, as ``_`` is a word character.
SQL_TABLE = re.compile(
    r"\b(?:from|into|update|join|table|truncate)\s+(?:\"?public\"?\.)?\"?case_duration\b",
    re.IGNORECASE,
)
TABLE_FACTORIES = frozenset({"table", "Table"})


def _references(tree: ast.AST) -> list[tuple[int, str]]:
    """Where a module names the ORM class or the table."""
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        match node:
            case ast.Name(id=name) if name == ORM_CLASS:
                found.append((node.lineno, name))
            case ast.Attribute(attr=attr) if attr == ORM_CLASS:
                found.append((node.lineno, attr))
            case ast.ImportFrom(names=names):
                found.extend(
                    (node.lineno, alias.name)
                    for alias in names
                    if alias.name == ORM_CLASS
                )
            case ast.Call(
                func=ast.Name(id=func) | ast.Attribute(attr=func),
                args=[ast.Constant(value=str() as first), *_],
            ) if func in TABLE_FACTORIES and first == TABLE:
                found.append((node.lineno, f"{func}({first!r})"))
            case ast.Constant(value=str() as text) if SQL_TABLE.search(text):
                found.append((node.lineno, text.strip()[:80]))
    return found


def _scan(paths: list[Path]) -> dict[str, list[tuple[int, str]]]:
    hits: dict[str, list[tuple[int, str]]] = {}
    for path in paths:
        if path in ALLOWED:
            continue
        found = _references(ast.parse(path.read_text(), filename=str(path)))
        if found:
            hits[str(path.relative_to(ROOT))] = found
    return hits


def test_only_the_orm_model_names_the_case_duration_table() -> None:
    paths = [path for root in SCANNED for path in root.rglob("*.py")]
    assert paths

    assert _scan(paths) == {}


@pytest.mark.parametrize(
    "source",
    [
        "from tracecat.db.models import CaseDuration",
        "from tracecat.db import models\nmodels.CaseDuration",
        "select(CaseDuration.id)",
        "text('DELETE FROM case_duration WHERE id = :id')",
        "sa.table('case_duration')",
    ],
)
def test_guard_catches_a_reference(source: str) -> None:
    assert _references(ast.parse(source))


@pytest.mark.parametrize(
    "source",
    [
        "from tracecat.db.models import CaseDurationDefinition",
        "select(CaseDurationDefinition.id)",
        "text('SELECT * FROM case_duration_definition')",
        "CASE_DURATION = 'case_duration'",
    ],
)
def test_guard_ignores_definitions_and_the_sync_resource_type(source: str) -> None:
    assert not _references(ast.parse(source))
