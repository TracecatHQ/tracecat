"""Release checks for the built-in content pack.

1. Each workflow's declared ``requires`` matches the connections its actions
   actually use, in both directions.
2. Released identities and table columns survive: compared against
   ``tests/data/content_pack_released.yml``, the last released pack.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from tracecat.content_pack.dependencies import (
    validate_content_pack_workflow_dependencies,
)
from tracecat.content_pack.manifest import load_manifest

RELEASED_PATH = Path(__file__).parents[1] / "data" / "content_pack_released.yml"


def test_workflow_requires_match_derived_dependencies() -> None:
    validate_content_pack_workflow_dependencies(load_manifest())


def test_released_identities_and_table_columns_are_kept() -> None:
    released = yaml.safe_load(RELEASED_PATH.read_text(encoding="utf-8"))
    manifest = load_manifest()
    current: dict[str, set[str]] = {
        "categories": {item.id for item in manifest.categories},
        "connections": {item.id for item in manifest.connections},
        "skills": {item.slug for item in manifest.skills},
        "agents": {item.slug for item in manifest.agents},
        "workflows": {item.alias for item in manifest.workflows},
        "tables": {item.name for item in manifest.tables},
    }
    missing = {
        kind: sorted(set(released[kind]) - ids)
        for kind, ids in current.items()
        if set(released[kind]) - ids
    }
    assert not missing, f"Released identities were removed or renamed: {missing}"

    tables = {table.name: table for table in manifest.tables}
    for name, released_columns in released["tables"].items():
        columns = {
            column.name: {
                "name": column.name,
                "type": column.type.value,
                "unique": column.unique,
            }
            for column in tables[name].columns
        }
        for released_column in released_columns:
            assert columns.get(released_column["name"]) == released_column, (
                f"Released column {released_column['name']!r} on table {name!r} "
                "was removed or changed"
            )
