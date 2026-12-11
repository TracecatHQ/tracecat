"""Tests for leaf artifact enums and import isolation."""

from __future__ import annotations

import subprocess
import sys

from tracecat.artifacts import enums as artifact_enums
from tracecat.artifacts import mentions as artifact_mentions


def test_mentions_reexports_identical_enum_classes() -> None:
    """Existing imports from mentions resolve to the exact leaf enum classes."""
    assert artifact_mentions.ArtifactFieldKind is artifact_enums.ArtifactFieldKind
    assert artifact_mentions.ArtifactFieldColor is artifact_enums.ArtifactFieldColor


def test_leaf_enums_import_without_heavy_dependencies() -> None:
    """Importing tracecat.artifacts.enums must not pull services or polyfile."""
    script = """
import sys
from tracecat.artifacts.enums import ArtifactFieldColor, ArtifactFieldKind

assert ArtifactFieldKind.STATUS == "status"
assert ArtifactFieldColor.RED == "red"

forbidden = (
    "tracecat.cases.service",
    "tracecat.agent.service",
    "polyfile",
    "fickling",
    "sqlalchemy",
)
loaded = [
    m for m in sys.modules
    if any(m == prefix or m.startswith(prefix + ".") for prefix in forbidden)
]
assert not loaded, f"Unexpected modules loaded: {loaded}"
"""
    subprocess.run([sys.executable, "-c", script], check=True)
