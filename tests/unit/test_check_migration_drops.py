"""Exercise the drop comparison and drops.toml matching without a database."""

from typing import Any

import pytest
from check_migration_drops import (
    Drop,
    Entry,
    Snapshot,
    check_drops,
    find_drops,
    parse_entries,
)

BASE: Snapshot = frozenset(
    {
        ("public", "agent_preset", "id"),
        ("public", "agent_preset", "library_skills"),
        ("public", "skill_library_install", "id"),
        ("public", "skill_library_install", "slug"),
        ("public", "unmapped", "id"),
        ("public", "unmapped", "legacy"),
    }
)


def without(snapshot: Snapshot, *tables_or_columns: tuple[str, ...]) -> Snapshot:
    return frozenset(
        column
        for column in snapshot
        if not any(column[: len(item)] == item for item in tables_or_columns)
    )


def entry(revision: str, table: str, *columns: str) -> Entry:
    return Entry(revision, "public", table, columns, "synthetic")


def test_no_new_revisions_means_no_drops() -> None:
    assert find_drops([("base", BASE)]) == []


def test_a_dropped_table_is_reported_once_not_per_column() -> None:
    head = without(BASE, ("public", "skill_library_install"))
    assert find_drops([("base", BASE), ("r1", head)]) == [
        Drop("r1", "public", "skill_library_install", None)
    ]


def test_a_table_with_no_columns_left_still_counts_as_present() -> None:
    base = BASE | {("public", "empty", None)}
    assert find_drops([("base", base), ("r1", base)]) == []
    assert find_drops([("base", base), ("r1", BASE)]) == [
        Drop("r1", "public", "empty", None)
    ]


def test_a_detached_partition_column_drop_is_a_drop() -> None:
    partition = {
        ("public", "changes_default", None),
        ("public", "changes_default", "old"),
    }
    base = BASE | partition
    head = BASE | {("public", "changes_default", None)}
    assert find_drops([("base", base), ("r1", head)]) == [
        Drop("r1", "public", "changes_default", "old")
    ]


PARTITIONED = frozenset(
    {
        ("public", "changes", None),
        ("public", "changes", "old"),
        ("public", "changes_p202612", None),
        ("public", "changes_p202612", "old"),
        ("public", "changes_p202701", None),
        ("public", "changes_p202701", "old"),
    }
)
PARENTS = {
    ("public", "changes_p202612"): ("public", "changes"),
    ("public", "changes_p202701"): ("public", "changes"),
}


def test_a_parent_drop_covers_its_date_named_partitions() -> None:
    head = without(PARTITIONED, *((t[0], t[1], "old") for t in PARTITIONED))
    assert find_drops([("base", PARTITIONED), ("r1", head)], [PARENTS, PARENTS]) == [
        Drop("r1", "public", "changes", "old"),
        Drop("r1", "public", "changes_p202612", "old", via_parent=True),
        Drop("r1", "public", "changes_p202701", "old", via_parent=True),
    ]
    tables_dropped = frozenset[tuple[str, str, str | None]]()
    assert find_drops(
        [("base", PARTITIONED), ("r1", tables_dropped)], [PARENTS, {}]
    ) == [
        Drop("r1", "public", "changes", None),
        Drop("r1", "public", "changes_p202612", None, via_parent=True),
        Drop("r1", "public", "changes_p202701", None, via_parent=True),
    ]


def test_a_partition_drop_without_its_parent_is_reported() -> None:
    head = without(PARTITIONED, ("public", "changes_p202612", "old"))
    assert find_drops([("base", PARTITIONED), ("r1", head)], [PARENTS, PARENTS]) == [
        Drop("r1", "public", "changes_p202612", "old")
    ]


def test_a_partition_detached_in_the_dropping_revision_keeps_its_own_drop() -> None:
    detached = {("public", "changes_p202701"): ("public", "changes")}
    head = without(PARTITIONED, *((t[0], t[1], "old") for t in PARTITIONED))
    # r1 detaches changes_p202612 and drops "old" from every table.
    assert find_drops([("base", PARTITIONED), ("r1", head)], [PARENTS, detached]) == [
        Drop("r1", "public", "changes", "old"),
        Drop("r1", "public", "changes_p202612", "old"),
        Drop("r1", "public", "changes_p202701", "old", via_parent=True),
    ]


def test_a_partition_detached_earlier_keeps_its_own_drop() -> None:
    detached = {("public", "changes_p202701"): ("public", "changes")}
    head = without(PARTITIONED, *((t[0], t[1], "old") for t in PARTITIONED))
    # r1 detaches changes_p202612; r2 drops "old" from every table.
    steps = [("base", PARTITIONED), ("r1", PARTITIONED), ("r2", head)]
    assert find_drops(steps, [PARENTS, detached, detached]) == [
        Drop("r2", "public", "changes", "old"),
        Drop("r2", "public", "changes_p202612", "old"),
        Drop("r2", "public", "changes_p202701", "old", via_parent=True),
    ]


def test_drops_covered_by_a_parent_need_no_entry_but_obey_rule_1() -> None:
    drops = [
        Drop("r1", "public", "changes", "old"),
        Drop("r1", "public", "changes_p202612", "old", via_parent=True),
        Drop("r1", "public", "agent_preset", "library_skills", via_parent=True),
    ]
    errors = check_drops(drops, MAPPED, [entry("r1", "changes", "old")], ["r1"])
    assert len(errors) == 1
    assert "agent_preset.library_skills" in errors[0] and "rule 1" in errors[0]


def test_a_rename_is_a_drop_of_the_old_name() -> None:
    head = without(BASE, ("public", "unmapped", "legacy")) | {
        ("public", "unmapped", "renamed")
    }
    assert find_drops([("base", BASE), ("r1", head)]) == [
        Drop("r1", "public", "unmapped", "legacy")
    ]


def test_each_drop_names_the_revision_that_removed_it() -> None:
    after_r1 = BASE | {("public", "added", "id")}
    after_r2 = without(after_r1, ("public", "unmapped", "legacy"))
    after_r3 = without(after_r2, ("public", "agent_preset", "library_skills"))
    assert find_drops(
        [("base", BASE), ("r1", after_r1), ("r2", after_r2), ("r3", after_r3)]
    ) == [
        Drop("r3", "public", "agent_preset", "library_skills"),
        Drop("r2", "public", "unmapped", "legacy"),
    ]


def test_dropping_and_recreating_within_the_range_is_not_a_drop() -> None:
    dropped = without(BASE, ("public", "unmapped", "legacy"))
    assert find_drops([("base", BASE), ("r1", dropped), ("r2", BASE)]) == []


def test_drops_of_tables_added_in_the_range_are_ignored() -> None:
    added = BASE | {("public", "scratch", "id")}
    assert find_drops([("base", BASE), ("r1", added), ("r2", BASE)]) == []


MAPPED = {
    ("public", "agent_preset"): frozenset({"id", "library_skills"}),
    ("public", "skill_library_install"): frozenset({"id", "slug"}),
}


@pytest.mark.parametrize(
    "drop",
    [
        Drop("r1", "public", "agent_preset", "library_skills"),
        Drop("r1", "public", "skill_library_install", None),
    ],
)
def test_rule_1_rejects_mapped_drops_even_with_an_entry(drop: Drop) -> None:
    matching = Entry(drop.revision, drop.schema, drop.table, (), "synthetic")
    if drop.column is not None:
        matching = entry(drop.revision, drop.table, drop.column)
    errors = check_drops([drop], MAPPED, [matching], ["r1"])
    assert len(errors) == 1
    assert "rule 1" in errors[0] and drop.name in errors[0] and "r1" in errors[0]


def test_rule_2_accepts_unmapped_drops_with_matching_entries() -> None:
    drops = [
        Drop("r1", "public", "unmapped", "legacy"),
        Drop("r1", "public", "old_table", None),
    ]
    entries = [entry("r1", "unmapped", "legacy"), entry("r1", "old_table")]
    assert check_drops(drops, MAPPED, entries, ["r1"]) == []


@pytest.mark.parametrize(
    "entries",
    [
        [],
        [entry("r2", "unmapped", "legacy")],  # wrong revision
        [entry("r1", "unmapped", "other")],  # wrong column
        [entry("r1", "unmapped")],  # table entry for a column drop
    ],
)
def test_rule_2_rejects_drops_without_a_matching_entry(entries: list[Entry]) -> None:
    drop = Drop("r1", "public", "unmapped", "legacy")
    errors = check_drops([drop], MAPPED, entries, ["r1", "r2"])
    assert any("unmapped.legacy" in e and "no matching entry" in e for e in errors)


def test_rule_2_rejects_entries_for_new_revisions_that_match_no_drop() -> None:
    drops = [Drop("r1", "public", "unmapped", "legacy")]
    entries = [entry("r1", "unmapped", "legacy", "not_dropped")]
    assert check_drops(drops, MAPPED, entries, ["r1"]) == [
        "alembic/drops.toml entry for r1: rule 2, unmapped.not_dropped is not "
        "dropped by that revision."
    ]


def test_rule_2_rejects_a_table_entry_when_only_columns_are_dropped() -> None:
    drops = [Drop("r1", "public", "unmapped", "legacy")]
    entries = [entry("r1", "unmapped", "legacy"), entry("r1", "unmapped")]
    errors = check_drops(drops, MAPPED, entries, ["r1"])
    assert errors == [
        "alembic/drops.toml entry for r1: rule 2, unmapped is not dropped by "
        "that revision."
    ]


def test_entries_for_older_revisions_are_history() -> None:
    entries = [entry("old", "agent_preset", "library_skills"), entry("old", "gone")]
    assert check_drops([], MAPPED, entries, ["r1"]) == []


def test_parse_entries_reads_tables_columns_and_schemas() -> None:
    data: dict[str, Any] = {
        "drop": [
            {"revision": "r1", "table": "t", "columns": ["a", "b"], "reason": "x"},
            {"revision": "r1", "table": "ws.t", "reason": "y"},
        ]
    }
    assert parse_entries(data) == [
        Entry("r1", "public", "t", ("a", "b"), "x"),
        Entry("r1", "ws", "t", (), "y"),
    ]
    assert parse_entries({}) == []


@pytest.mark.parametrize(
    "raw",
    [
        {"revision": "r1", "table": "t", "columns": ["a"]},  # no reason
        {"revision": "r1", "table": "t", "columns": ["a"], "reason": " "},
        {"revision": "r1", "table": "t", "columns": [], "reason": "x"},
        {"revision": "r1", "table": "t", "columns": "a", "reason": "x"},
        {"revision": "r1", "table": "t", "reason": "x", "column": "a"},  # typo
        {"table": "t", "reason": "x"},
    ],
)
def test_parse_entries_rejects_malformed_entries(raw: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        parse_entries({"drop": [raw]})


def test_parse_entries_rejects_unknown_top_level_keys() -> None:
    with pytest.raises(ValueError):
        parse_entries({"drops": []})
