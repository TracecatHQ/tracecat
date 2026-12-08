"""Tests for parsing and matching the managed resources package include file."""

from __future__ import annotations

import pytest

from tracecat.managed_resources.include import (
    PackageIncludeError,
    PackageResourceKey,
    matched_resources,
    parse_package_include,
    render_package_include,
    unmatched_patterns,
)
from tracecat.workspace_sync.enums import SyncResourceType

WORKFLOW_A = PackageResourceKey(SyncResourceType.WORKFLOW, "wf-a")
WORKFLOW_B = PackageResourceKey(SyncResourceType.WORKFLOW, "wf-b")
SKILL = PackageResourceKey(SyncResourceType.SKILL, "triage-notes")
TABLE = PackageResourceKey(SyncResourceType.TABLE, "iocs")

# Each file is a group of names; these files have one name each.
PATHS = {
    WORKFLOW_A: [("workflows/wf-a/definition.yml",)],
    WORKFLOW_B: [("workflows/wf-b/definition.yml",)],
    SKILL: [
        ("skills/triage-notes/skill.yml",),
        ("skills/triage-notes/files/SKILL.md",),
    ],
    TABLE: [("tables/iocs/table.yml",)],
}


def test_allowlist_selects_only_matching_resources() -> None:
    include = parse_package_include("workflows/wf-a/**\nskills/triage-notes/**\n")

    assert matched_resources(include, PATHS) == {WORKFLOW_A, SKILL}


def test_malformed_pattern_is_an_error() -> None:
    with pytest.raises(PackageIncludeError):
        parse_package_include("!\n")


def test_pattern_matching_nothing_is_reported() -> None:
    include = parse_package_include(
        "workflows/wf-a/**\nworkflows/gone/**\n!workflows/other/**\n"
    )

    all_paths = [name for files in PATHS.values() for names in files for name in names]
    # Negations are not reported even when they remove nothing.
    assert unmatched_patterns(include, all_paths) == ["workflows/gone/**"]


def test_render_keeps_order_dedupes_and_round_trips() -> None:
    content = render_package_include(
        ["workflows/wf-b/**", "workflows/wf-a/**", "workflows/wf-a/**", "  "]
    )

    assert content.startswith("# ")
    assert parse_package_include(content).patterns == (
        "workflows/wf-b/**",
        "workflows/wf-a/**",
    )
