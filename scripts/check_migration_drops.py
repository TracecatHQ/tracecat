#!/usr/bin/env python3
"""Fail when new migrations drop a table or column that exists at the base commit.

Migrates an empty Postgres database (TRACECAT__DB_URI) to the base commit's
head, then one revision at a time to this checkout's head, and records every
table and column after each step. Anything present at the base head and gone at
the end is a drop; a rename counts as a drop of the old name.

Rule 1: a drop fails if the base commit's ORM still maps it. Old app pods
still read it while the new release migrates.
Rule 2: every other drop needs an entry in alembic/drops.toml, and every entry
for a new revision must match a drop.
"""

import argparse
import json
import os
import subprocess
import sys
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

DROPS_FILE = Path("alembic/drops.toml")
DOCS = 'alembic/AGENTS.md, section "Dropping tables and columns"'

# (schema, table, column); column None records that the table exists.
type Column = tuple[str, str, str | None]
# (schema, table)
type Table = tuple[str, str]
type Snapshot = frozenset[Column]

# Every ordinary and partitioned table in application schemas, partitions
# included, and each one's columns. A partition is a table in its own right
# (it can be detached), so its columns are tracked too.
SNAPSHOT_SQL = """
WITH t AS (
  SELECT c.oid, n.nspname, c.relname
  FROM pg_catalog.pg_class c
  JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
  WHERE c.relkind IN ('r', 'p')
    AND n.nspname NOT IN ('pg_catalog', 'information_schema')
    AND n.nspname NOT LIKE 'pg\\_%'
    AND NOT (n.nspname = 'public' AND c.relname = 'alembic_version')
)
SELECT nspname, relname, NULL FROM t
UNION ALL
SELECT t.nspname, t.relname, a.attname
FROM t JOIN pg_catalog.pg_attribute a ON a.attrelid = t.oid
WHERE a.attnum > 0 AND NOT a.attisdropped
"""

# Each partition and its parent. Partition names can depend on the date (for
# example monthly partitions), so a drop on the parent covers its partitions.
PARENTS_SQL = """
SELECT cn.nspname, c.relname, pn.nspname, p.relname
FROM pg_catalog.pg_inherits i
JOIN pg_catalog.pg_class c ON c.oid = i.inhrelid
JOIN pg_catalog.pg_namespace cn ON cn.oid = c.relnamespace
JOIN pg_catalog.pg_class p ON p.oid = i.inhparent
JOIN pg_catalog.pg_namespace pn ON pn.oid = p.relnamespace
WHERE c.relispartition
"""

# Runs in a subprocess from the base checkout, so `tracecat` resolves to the
# base commit's package instead of this checkout's.
MAPPED_TABLES_CODE = """
import json, sys
from pathlib import Path
import tracecat
from tracecat.db.models import Base
root = Path.cwd().resolve()
if not Path(tracecat.__file__).resolve().is_relative_to(root):
    sys.exit(f"Imported tracecat from {tracecat.__file__}, not from {root}")
json.dump(
    {f"{t.schema or 'public'}.{t.name}": [c.name for c in t.columns]
     for t in Base.metadata.tables.values()},
    sys.stdout,
)
"""


@dataclass(frozen=True)
class Drop:
    revision: str
    schema: str
    table: str
    column: str | None  # None when the whole table is dropped
    # A partition's drop that its parent's drop covers: rule 1 still applies,
    # but it needs no entry of its own.
    via_parent: bool = False

    @property
    def name(self) -> str:
        table = self.table if self.schema == "public" else f"{self.schema}.{self.table}"
        return table if self.column is None else f"{table}.{self.column}"


@dataclass(frozen=True)
class Entry:
    revision: str
    schema: str
    table: str
    columns: tuple[str, ...]  # empty when the whole table is dropped
    reason: str


def _last_removal[T](
    steps: Sequence[tuple[str, Snapshot]], present: Iterable[set[T]], item: T
) -> str:
    """Return the revision of the last step that removed ``item``."""
    revision = steps[-1][0]
    previous: set[T] | None = None
    for (step_revision, _), current in zip(steps, present, strict=True):
        if previous is not None and item in previous and item not in current:
            revision = step_revision
        previous = current
    return revision


def find_drops(
    steps: Sequence[tuple[str, Snapshot]],
    parents: Sequence[Mapping[Table, Table]] | None = None,
) -> list[Drop]:
    """Compare the first snapshot (base head) with the last (this checkout's head).

    ``steps`` pairs each revision with the schema after it, starting with the
    base head. Each drop names the revision that last removed it.
    ``parents[i]`` maps each partition to its parent after step ``i``. A
    partition's drop is marked ``via_parent`` when its parent has the same
    drop in the same revision and the partition was attached to that parent
    before the revision and, for a column drop, still is after it.
    """
    if len(steps) < 2:
        return []
    columns = [set(snapshot) for _, snapshot in steps]
    tables = [{(s, t) for s, t, _ in snapshot} for _, snapshot in steps]
    drops: list[Drop] = []
    for schema, table in sorted(tables[0] - tables[-1]):
        revision = _last_removal(steps, tables, (schema, table))
        drops.append(Drop(revision, schema, table, None))
    dropped = sorted((s, t, c) for s, t, c in columns[0] - columns[-1] if c is not None)
    for schema, table, column in dropped:
        if (schema, table) not in tables[-1]:
            continue  # reported as a table drop
        revision = _last_removal(steps, columns, (schema, table, column))
        drops.append(Drop(revision, schema, table, column))
    if not parents:
        return drops
    keys = {(d.revision, d.schema, d.table, d.column) for d in drops}
    index = {revision: i for i, (revision, _) in enumerate(steps)}

    def covered(d: Drop) -> bool:
        i = index[d.revision]
        parent = parents[i - 1].get((d.schema, d.table))
        return (
            parent is not None
            and (d.revision, *parent, d.column) in keys
            and (d.column is None or parents[i].get((d.schema, d.table)) == parent)
        )

    return [replace(d, via_parent=True) if covered(d) else d for d in drops]


def _split_table(name: str) -> Table:
    schema, _, table = name.rpartition(".")
    return (schema or "public", table)


def parse_entries(data: Mapping[str, Any]) -> list[Entry]:
    """Validate the parsed drops file."""
    unknown = set(data) - {"drop"}
    if unknown:
        raise ValueError(f"{DROPS_FILE}: unknown top-level keys {sorted(unknown)}.")
    entries: list[Entry] = []
    for index, raw in enumerate(data.get("drop", [])):
        where = f"{DROPS_FILE}: [[drop]] #{index + 1}"
        if not isinstance(raw, dict):
            raise ValueError(f"{where} must be a table.")
        unknown = set(raw) - {"revision", "table", "columns", "reason"}
        if unknown:
            raise ValueError(f"{where} has unknown keys {sorted(unknown)}.")
        for key in ("revision", "table", "reason"):
            value = raw.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{where} needs a non-empty string {key!r}.")
        columns = raw.get("columns", [])
        if (
            not isinstance(columns, list)
            or ("columns" in raw and not columns)
            or not all(isinstance(c, str) and c for c in columns)
        ):
            raise ValueError(
                f"{where}: 'columns' must be a non-empty list of names; "
                "leave it out when the whole table is dropped."
            )
        schema, table = _split_table(raw["table"])
        entries.append(
            Entry(raw["revision"], schema, table, tuple(columns), raw["reason"])
        )
    return entries


def _matches(entry: Entry, drop: Drop) -> bool:
    if (entry.revision, entry.schema, entry.table) != (
        drop.revision,
        drop.schema,
        drop.table,
    ):
        return False
    if drop.column is None:
        return not entry.columns
    return drop.column in entry.columns


def check_drops(
    drops: Sequence[Drop],
    mapped: Mapping[Table, frozenset[str]],
    entries: Sequence[Entry],
    new_revisions: Iterable[str],
) -> list[str]:
    """Return one message per broken rule; empty when the drops are allowed."""
    errors: list[str] = []
    for drop in drops:
        table = (drop.schema, drop.table)
        if table in mapped and (drop.column is None or drop.column in mapped[table]):
            errors.append(
                f"{drop.name} (dropped by {drop.revision}): rule 1, the base "
                "commit's ORM still maps it, so the running app still reads it. "
                "Stop using it in one release and drop it in a later one."
            )
        elif not drop.via_parent and not any(
            _matches(entry, drop) for entry in entries
        ):
            errors.append(
                f"{drop.name} (dropped by {drop.revision}): rule 2, no matching "
                f"entry in {DROPS_FILE}."
            )
    revisions = set(new_revisions)
    for entry in entries:
        if entry.revision not in revisions:
            continue  # history
        stale = [
            Drop(entry.revision, entry.schema, entry.table, column).name
            for column in entry.columns or (None,)
            if not any(
                _matches(entry, drop) and drop.column == column for drop in drops
            )
        ]
        if stale:
            errors.append(
                f"{DROPS_FILE} entry for {entry.revision}: rule 2, "
                f"{', '.join(stale)} is not dropped by that revision."
            )
    return errors


def load_entries(path: Path = DROPS_FILE) -> list[Entry]:
    with path.open("rb") as file:
        return parse_entries(tomllib.load(file))


def load_mapped_tables(base_root: Path) -> dict[Table, frozenset[str]]:
    """Return the tables and columns the base commit's ORM maps."""
    env = {**os.environ, "PYTHONPATH": str(base_root.resolve())}
    result = subprocess.run(
        [sys.executable, "-c", MAPPED_TABLES_CODE],
        cwd=base_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Could not load the base commit's models:\n{result.stderr.strip()}"
        )
    return {
        _split_table(name): frozenset(columns)
        for name, columns in json.loads(result.stdout).items()
    }


def migrate_and_snapshot(
    db_uri: str, base_head: str, new_revisions: Sequence[str]
) -> tuple[list[tuple[str, Snapshot]], list[dict[Table, Table]]]:
    """Migrate an empty database to ``base_head``, then step through the rest.

    Returns the snapshot and each partition's parent after each step.
    """
    import sqlalchemy as sa

    engine = sa.create_engine(db_uri, poolclass=sa.pool.NullPool)

    def snapshot() -> Snapshot:
        with engine.connect() as connection:
            rows = connection.execute(sa.text(SNAPSHOT_SQL))
            return frozenset(
                (str(s), str(t), None if c is None else str(c)) for s, t, c in rows
            )

    with engine.connect() as connection:
        versioned = connection.scalar(
            sa.text("SELECT to_regclass('public.alembic_version') IS NOT NULL")
        )
    if versioned or snapshot():
        raise RuntimeError("The check needs an empty database.")
    steps: list[tuple[str, Snapshot]] = []
    parents: list[dict[Table, Table]] = []
    for revision in (base_head, *new_revisions):
        # A subprocess per step, like the deploy job: env.py must import the
        # models before any revision file is loaded.
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", revision], check=True
        )
        # A symbolic id such as "base" or "--help" would make the step a no-op.
        with engine.connect() as connection:
            versions = connection.execute(
                sa.text("SELECT version_num FROM public.alembic_version")
            ).scalars()
            if list(versions) != [revision]:
                raise RuntimeError(f"alembic upgrade {revision} did not reach it.")
        steps.append((revision, snapshot()))
        with engine.connect() as connection:
            rows = connection.execute(sa.text(PARENTS_SQL))
            parents.append(
                {(str(cs), str(ct)): (str(ps), str(pt)) for cs, ct, ps, pt in rows}
            )
    engine.dispose()
    return steps, parents


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-root",
        type=Path,
        required=True,
        help="Checkout of the base commit (repository root).",
    )
    args = parser.parse_args(argv)

    from alembic.config import Config
    from alembic.script import ScriptDirectory

    try:
        entries = load_entries()
        # from_config applies prepend_sys_path first, so revision files that
        # import tracecat get this checkout's package.
        scripts = ScriptDirectory.from_config(Config("alembic.ini"))
        base_head = ScriptDirectory(str(args.base_root / "alembic")).get_current_head()
        head = scripts.get_current_head()
        if base_head is None or head is None:
            raise ValueError("Expected one Alembic head at base and head.")
        new_revisions = [
            r.revision
            for r in reversed(list(scripts.walk_revisions(base=base_head, head=head)))
            if r.revision != base_head
        ]
        if not new_revisions:
            print(f"Migration drop check OK: no revisions after {base_head}.")
            return 0
        db_uri = os.environ.get("TRACECAT__DB_URI")
        if not db_uri:
            raise ValueError("Set TRACECAT__DB_URI to an empty Postgres database.")
        # Before any PR migration runs, so none can change the base checkout.
        mapped = load_mapped_tables(args.base_root)
        steps, parents = migrate_and_snapshot(db_uri, base_head, new_revisions)
        drops = find_drops(steps, parents)
        errors = check_drops(drops, mapped, entries, new_revisions)
    except (
        ValueError,
        RuntimeError,
        OSError,
        subprocess.CalledProcessError,
        tomllib.TOMLDecodeError,
    ) as exc:
        print(f"Migration drop check failed: {exc}", file=sys.stderr)
        return 1
    if errors:
        print("Migration drop check failed:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        print(f"See {DOCS}.", file=sys.stderr)
        return 1
    print(
        f"Migration drop check OK: {len(new_revisions)} revision(s) after "
        f"{base_head}, {sum(not d.via_parent for d in drops)} drop(s), each "
        f"listed in {DROPS_FILE}."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
