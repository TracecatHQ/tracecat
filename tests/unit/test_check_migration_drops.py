"""Unit tests for the static Alembic migration drop scanner."""

from pathlib import Path
from typing import Any

import pytest
from check_migration_drops import main, parse_entries, parse_orm_sources

_WORKFLOW_MODEL = """
class Workflow(Base):
    __tablename__ = "workflow"
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column()
"""


def _setup_roots(tmp_path: Path, *, base_models: str = "") -> tuple[Path, Path, Path]:
    base_root = tmp_path / "base"
    head_root = tmp_path / "head"
    (base_root / "alembic" / "versions").mkdir(parents=True)
    (head_root / "alembic" / "versions").mkdir(parents=True)
    if base_models:
        models_path = base_root / "tracecat" / "db" / "models.py"
        models_path.parent.mkdir(parents=True)
        models_path.write_text(base_models, encoding="utf-8")
    drops = head_root / "alembic" / "drops.toml"
    drops.write_text("", encoding="utf-8")
    return base_root, head_root, drops


def _write_rev(
    repo_root: Path,
    rev: str,
    upgrade_body: str,
    *,
    downgrade_body: str = "pass",
    docstring: str | None = None,
    filename: str | None = None,
) -> Path:
    indented_up = "\n".join(f"    {line}" for line in upgrade_body.splitlines())
    indented_down = "\n".join(f"    {line}" for line in downgrade_body.splitlines())
    doc = docstring or f"synthetic migration {rev}"
    src = (
        f'"""{doc}"""\n\n'
        f'revision: str = "{rev}"\n'
        f'down_revision: str | None = "base0000"\n\n'
        f"def upgrade() -> None:\n{indented_up}\n\n"
        f"def downgrade() -> None:\n{indented_down}\n"
    )
    path = repo_root / "alembic" / "versions" / (filename or f"{rev}_synthetic.py")
    path.write_text(src, encoding="utf-8")
    return path


def _run(
    base_root: Path,
    head_root: Path,
    capsys: pytest.CaptureFixture[str],
    drops: Path | None = None,
) -> tuple[int, str, str]:
    argv = ["--base-root", str(base_root), "--head-root", str(head_root)]
    if drops is not None:
        argv.extend(["--drops-file", str(drops)])
    rc = main(argv)
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def test_op_drop_column_fails_without_entry_and_passes_with_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base, head, drops = _setup_roots(tmp_path)
    rev_file = _write_rev(head, "r1", 'op.drop_column("widget", "legacy")')

    rc, _, err = _run(base, head, capsys)
    assert rc == 1
    assert str(rev_file) in err
    assert "op.drop_column" in err
    assert "rule 2" in err
    assert "widget.legacy" in err
    assert 'alembic/AGENTS.md, section "Dropping tables and columns"' in err

    drops.write_text(
        '[[drop]]\nrevision = "r1"\ntable = "widget"\n'
        'columns = ["legacy"]\nreason = "Removed in prior release."\n',
        encoding="utf-8",
    )
    rc, out, err = _run(base, head, capsys)
    assert rc == 0, err
    assert "Migration drop check OK" in out


def test_rule_1_rejects_live_drops_even_with_entries(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base_models = """
class AgentPreset(Base):
    __tablename__ = "agent_preset"
    id: Mapped[int] = mapped_column(primary_key=True)
    library_skills: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)

class SkillLibraryInstall(Base):
    __tablename__ = "skill_library_install"
    id: Mapped[int] = mapped_column(primary_key=True)
"""
    base, head, drops = _setup_roots(tmp_path, base_models=base_models)
    _write_rev(
        head,
        "7b1e4c9a2d58",
        "op.execute('DROP TABLE IF EXISTS \"skill_library_install\"')\n"
        'op.execute(\'ALTER TABLE "agent_preset" DROP COLUMN IF EXISTS "library_skills"\')',
    )
    # Even with matching drops.toml entries, rule 1 has no override.
    drops.write_text(
        '[[drop]]\nrevision = "7b1e4c9a2d58"\ntable = "skill_library_install"\nreason = "x"\n\n'
        '[[drop]]\nrevision = "7b1e4c9a2d58"\ntable = "agent_preset"\n'
        'columns = ["library_skills"]\nreason = "x"\n',
        encoding="utf-8",
    )

    rc, _, err = _run(base, head, capsys)
    assert rc == 1
    assert err.count("rule 1") == 2
    assert "skill_library_install" in err
    assert "agent_preset.library_skills" in err
    assert "stale entry" not in err


def test_raw_sql_drop_uses_rule_2_once_unmapped_at_base(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base, head, drops = _setup_roots(tmp_path)
    _write_rev(
        head,
        "7b1e4c9a2d58",
        'op.execute(\'ALTER TABLE "agent_preset" DROP COLUMN IF EXISTS "library_skills"\')',
    )

    rc, _, err = _run(base, head, capsys)
    assert rc == 1
    assert "7b1e4c9a2d58" in err
    assert "rule 2" in err
    assert "SQL DROP COLUMN" in err
    assert "agent_preset.library_skills" in err

    drops.write_text(
        '[[drop]]\nrevision = "7b1e4c9a2d58"\ntable = "agent_preset"\n'
        'columns = ["library_skills"]\nreason = "Reads removed in prior release."\n',
        encoding="utf-8",
    )
    rc, _, err = _run(base, head, capsys)
    assert rc == 0, err


def test_drop_table_in_op_execute_and_op_drop_table(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base, head, drops = _setup_roots(tmp_path)
    _write_rev(
        head,
        "r2",
        "op.execute('DROP TABLE IF EXISTS \"skill_library_install\"')\n"
        'op.drop_table("old_cache", schema="ws")',
    )

    rc, _, err = _run(base, head, capsys)
    assert rc == 1
    assert "SQL DROP TABLE" in err
    assert "skill_library_install" in err
    assert "op.drop_table" in err
    assert "ws.old_cache" in err

    drops.write_text(
        '[[drop]]\nrevision = "r2"\ntable = "skill_library_install"\nreason = "Dead."\n\n'
        '[[drop]]\nrevision = "r2"\ntable = "ws.old_cache"\nreason = "Dead."\n',
        encoding="utf-8",
    )
    rc, _, err = _run(base, head, capsys)
    assert rc == 0, err


def test_renames_and_detach_partition_are_flagged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base, head, drops = _setup_roots(tmp_path)
    _write_rev(
        head,
        "r3",
        'op.rename_table("old_t", "new_t")\n'
        'op.alter_column("item", "old_col", new_column_name="new_col")\n'
        'op.execute("ALTER TABLE other RENAME COLUMN a TO b")\n'
        'op.execute("ALTER TABLE legacy RENAME TO legacy_v2")\n'
        'op.execute("ALTER TABLE events DETACH PARTITION events_p202612 CONCURRENTLY")',
    )

    rc, _, err = _run(base, head, capsys)
    assert rc == 1
    for expected in (
        "op.rename_table",
        "old_t",
        "op.alter_column(new_column_name)",
        "item.old_col",
        "SQL RENAME COLUMN",
        "other.a",
        "SQL RENAME TO",
        "legacy",
        "SQL DETACH PARTITION",
        "events_p202612",
    ):
        assert expected in err

    drops.write_text(
        '[[drop]]\nrevision = "r3"\ntable = "old_t"\nreason = "Renamed."\n\n'
        '[[drop]]\nrevision = "r3"\ntable = "item"\ncolumns = ["old_col"]\nreason = "Renamed."\n\n'
        '[[drop]]\nrevision = "r3"\ntable = "other"\ncolumns = ["a"]\nreason = "Renamed."\n\n'
        '[[drop]]\nrevision = "r3"\ntable = "legacy"\nreason = "Renamed."\n\n'
        '[[drop]]\nrevision = "r3"\ntable = "events_p202612"\nreason = "Detached."\n',
        encoding="utf-8",
    )
    rc, _, err = _run(base, head, capsys)
    assert rc == 0, err


def test_alter_table_drop_and_rename_without_column_keyword(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base_models = """
class Workflow(Base):
    __tablename__ = "workflow"
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column()

class Action(Base):
    __tablename__ = "action"
    id: Mapped[int] = mapped_column(primary_key=True)
    type: Mapped[str] = mapped_column()

class OrgDomain(Base):
    __tablename__ = "organization_domain"
    id: Mapped[int] = mapped_column(primary_key=True)
    domain: Mapped[str] = mapped_column()

class Example(Base):
    __tablename__ = "example"
    id: Mapped[int] = mapped_column(primary_key=True)
    identity: Mapped[str] = mapped_column()
    expression: Mapped[str] = mapped_column()
"""
    base, head, _ = _setup_roots(tmp_path, base_models=base_models)
    _write_rev(
        head,
        "r_opt",
        'op.execute("ALTER TABLE workflow DROP title")\n'
        'op.execute("ALTER TABLE workflow RENAME title TO heading")\n'
        'op.execute("ALTER TABLE action DROP type")\n'
        'op.execute("ALTER TABLE organization_domain DROP domain")\n'
        'op.execute("ALTER TABLE example DROP identity")\n'
        'op.execute("ALTER TABLE example DROP expression")\n'
        'op.execute("ALTER TABLE widget DROP IF EXISTS legacy")\n'
        'op.execute("ALTER TABLE widget RENAME old_name TO new_name")\n'
        'op.execute(f"ALTER TABLE {dyn_tbl} DROP dyn_col")\n'
        'op.execute(f"ALTER TABLE {dyn_tbl} RENAME dyn_col TO new_col")\n'
        # Non-column ALTER TABLE DROP/RENAME forms must not false-positive.
        'op.execute("ALTER TABLE widget DROP CONSTRAINT IF EXISTS uq_widget")\n'
        'op.execute("ALTER TABLE widget ALTER COLUMN keep DROP  DEFAULT")\n'
        'op.execute("ALTER TABLE widget ALTER COLUMN keep DROP NOT NULL")\n'
        'op.execute("ALTER TABLE widget ALTER keep DROP IDENTITY IF EXISTS")\n'
        'op.execute("ALTER TABLE widget ALTER COLUMN keep DROP EXPRESSION IF EXISTS")\n'
        'op.execute("ALTER TABLE widget RENAME CONSTRAINT old_ck TO new_ck")',
    )

    rc, _, err = _run(base, head, capsys)
    assert rc == 1
    assert err.count("rule 1") == 6
    assert "workflow.title" in err
    assert "action.type" in err
    assert "organization_domain.domain" in err
    assert "example.identity" in err
    assert "example.expression" in err
    assert "widget.legacy" in err
    assert "widget.old_name" in err
    assert err.count("add an entry naming what this drops") == 2
    assert "uq_widget" not in err
    assert "keep" not in err
    assert "old_ck" not in err


def test_double_space_and_comment_before_column_and_single_quoted_dashes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base, head, drops = _setup_roots(tmp_path, base_models=_WORKFLOW_MODEL)
    _write_rev(
        head,
        "r_ws",
        'op.execute("ALTER TABLE retired DROP  COLUMN old")\n'
        'op.execute("ALTER TABLE retired DROP/*cleanup*/COLUMN old2")',
    )
    drops.write_text(
        '[[drop]]\nrevision = "r_ws"\ntable = "retired"\n'
        'columns = ["old", "old2"]\nreason = "Retired."\n',
        encoding="utf-8",
    )
    rc, _, err = _run(base, head, capsys)
    assert rc == 0, err

    # Single-quoted '--' default must not mask a live DROP COLUMN on the same line.
    _write_rev(
        head,
        "r_q",
        "op.execute(\"ALTER TABLE workflow ADD COLUMN note text DEFAULT '--', DROP COLUMN title\")\n"
        'op.execute("ALTER TABLE workflow ADD COLUMN note2 text DEFAULT $$--$$, DROP COLUMN title")\n'
        "op.execute(\"ALTER TABLE workflow ADD COLUMN note3 text DEFAULT ';', DROP COLUMN title\")\n"
        "op.execute(\"ALTER TABLE workflow ADD COLUMN note4 text DEFAULT E'\\\\'--\\\\'', DROP COLUMN title\")\n"
        'op.execute("ALTER TABLE workflow /* outer /* inner */ still comment */ DROP COLUMN title")\n'
        "op.execute(\"DO $$ BEGIN EXECUTE $q$--$q$; EXECUTE 'DROP TABLE workflow'; END $$\")\n"
        "op.execute(r\"DO E'BEGIN\\nDROP TABLE workflow;\\nEND'\")\n"
        "op.execute(\"DO $$ BEGIN EXECUTE ('DROP TABLE workflow'); END $$\")\n"
        "op.execute(\"DO $$ BEGIN EXECUTE ( ('DROP TABLE workflow')); END $$\")\n"
        "op.execute(\"DO 'BEGIN '\\n'DROP TABLE workflow; END;'\")\n"
        "op.execute(\"DO U&'BEGIN DROP TABLE workflow; END'\")\n"
        "op.execute(r\"DO U&'BEGIN \\0044ROP TABLE workflow; END;'\")\n"
        "op.execute(r\"DO U&'BEGIN \\+000044ROP TABLE workflow; END;'\")\n"
        "op.execute(\"DO U&'BEGIN !0044ROP TABLE workflow; END;' UESCAPE '!'\")\n"
        "op.execute(\"DO U&'BEGIN !0044ROP TABLE workflow; END;' /* cleanup */ UESCAPE /* c */ '!'\")\n"
        "op.execute(\"DO 'BEGIN '\\n-- cleanup\\n'DROP TABLE workflow; END;'\")\n"
        'op.execute("ALTER TABLE workflow ADD COLUMN note$$flag int, DROP COLUMN title")\n'
        'op.execute("ALTER TABLE ONLY (workflow) DROP COLUMN title")\n'
        'op.execute("ALTER TABLE ONLY(workflow) DROP COLUMN title")\n'
        "op.execute('ALTER TABLE workflow DROP\"title\"')\n"
        "op.execute('ALTER TABLE workflow RENAME\"title\" TO heading')\n"
        "op.execute('ALTER TABLE\"workflow\" DROP title')\n"
        "op.execute('ALTER TABLE workflow RENAME \"title\"TO heading')\n"
        'op.execute(\'ALTER TABLE"workflow" DROP COLUMN"title"\')\n'
        "op.execute('ALTER TABLE workflow DROP COLUMN U&\"title\"')\n"
        "op.execute('ALTER TABLE U&\"workflow\" DROP COLUMN title')\n"
        "op.execute(\"DO $$ BEGIN EXECUTE (format('DROP TABLE workflow')); END $$\")\n"
        "op.execute(\"DO $$ BEGIN EXECUTE pg_catalog.format('DROP TABLE workflow'); END $$\")\n"
        "op.execute(\"DO $$ BEGIN EXECUTE N'DROP TABLE workflow'; END $$\")\n"
        "op.execute(\"DO $$ BEGIN EXECUTE TEXT 'DROP TABLE workflow'; END $$\")\n"
        "op.execute(\"DO $$ BEGIN EXECUTE pg_catalog.text 'DROP TABLE workflow'; END $$\")\n"
        "op.execute(\"DO $$ DECLARE q text := 'DROP TABLE workflow'; BEGIN EXECUTE q; END $$\")\n"
        "op.execute(\"DO $$ DECLARE q text; BEGIN q := 'DROP TABLE workflow'; EXECUTE q; END $$\")\n"
        'op.execute("DO $$ BEGIN ALTER TABLE workflow DROP COLUMN title; END; -- one-shot cleanup $$")\n'
        'op.execute("CREATE FUNCTION drop_title() RETURNS integer LANGUAGE plpgsql AS $$ BEGIN ALTER TABLE workflow DROP COLUMN title; RETURN 1; END $$")\n'
        'op.execute(f"ALTER SEQUENCE scratch_id_seq RESTART WITH {start}; ALTER TABLE workflow DROP title")\n'
        'op.execute(f"ALTER SEQUENCE scratch_id_seq RESTART WITH {start}; DROP TABLE workflow")\n'
        "op.execute(\"DO $$ BEGIN FOR r IN EXECUTE 'DROP TABLE workflow' LOOP END LOOP; END $$\")\n"
        'op.execute(f"DROP TABLE {scratch}, workflow")\n'
        'op.alter_column("workflow", "title", **{"new_column_name": "heading"})\n'
        'op.alter_column("workflow", "title", **{**{"new_column_name": "heading"}})',
    )
    rc, _, err = _run(base, head, capsys)
    assert rc == 1
    assert err.count("base ORM still maps workflow.title") == 20
    assert err.count("base ORM still maps workflow ") == 21


def test_sql_string_values_and_index_renames_do_not_false_positive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base, head, _ = _setup_roots(tmp_path, base_models=_WORKFLOW_MODEL)
    _write_rev(
        head,
        "r_safe",
        "op.execute(\"ALTER TABLE workflow ADD COLUMN note TEXT DEFAULT 'DROP TABLE workflow'\")\n"
        "op.execute('ALTER TABLE workflow ADD COLUMN \"DROP COLUMN title\" TEXT')\n"
        "op.execute(\"SELECT execute('DROP TABLE hidden')\")\n"
        'op.execute(f"ALTER TABLE {tbl} ALTER COLUMN {col} DROP DEFAULT")\n'
        'op.execute(f"ALTER TABLE {tbl} ALTER COLUMN {col} DROP NOT NULL")\n'
        'op.execute(f"ALTER TABLE {tbl} ALTER COLUMN {col} DROP IDENTITY")\n'
        'op.execute(f"ALTER TABLE {tbl} ALTER COLUMN {col} DROP EXPRESSION")\n'
        'op.execute("ALTER INDEX ix_widget RENAME TO ix_widget_v2")\n'
        'op.execute("ALTER SEQUENCE seq_old RENAME TO seq_new")\n'
        'op.execute("ALTER COLLATION c_old RENAME TO c_new")\n'
        "op.execute(\"CREATE FUNCTION migration_note() RETURNS text LANGUAGE SQL AS $$ SELECT 'DROP TABLE workflow' $$\")",
    )
    rc, out, err = _run(base, head, capsys)
    assert rc == 0, err
    assert "0 drop(s)" in out

    # Duplicate or conditional revision assignments in a new file must fail closed.
    for dup_src in (
        'revision = "r_safe"\nif True:\n    revision = "r_dup"\ndef upgrade() -> None:\n    pass\n',
        'revision = "r_safe"\nmatch True:\n    case True:\n        revision = "r_dup"\ndef upgrade() -> None:\n    pass\n',
        'revision = "r_safe"\ntry:\n    pass\nexcept* Exception:\n    revision = "r_dup"\ndef upgrade() -> None:\n    pass\n',
        'revision = "r_safe"\nrevision, branch_labels = "r_dup", None\ndef upgrade() -> None:\n    pass\n',
        'revision = "r_safe"\nrevision += "_dup"\ndef upgrade() -> None:\n    pass\n',
        'revision = "r_safe"\n_ = (revision := "r_dup")\ndef upgrade() -> None:\n    pass\n',
        'revision = "r_safe"\nfrom other import *\ndef upgrade() -> None:\n    pass\n',
    ):
        dup = head / "alembic" / "versions" / "dup_rev.py"
        dup.write_text(dup_src, encoding="utf-8")
        rc, _, err = _run(base, head, capsys)
        assert rc == 1
        assert "exactly one static revision" in err
        dup.unlink()

    # ALTER SCHEMA / MATERIALIZED VIEW ... RENAME TO must still be flagged.
    _write_rev(
        head,
        "r_schema",
        'op.execute("ALTER SCHEMA ws RENAME TO ws_v2")\n'
        'op.execute("ALTER MATERIALIZED VIEW live_mv RENAME TO live_mv_old")',
    )
    rc, _, err = _run(base, head, capsys)
    assert rc == 1
    assert err.count("SQL RENAME TO") == 2


def test_schema_qualified_sql_and_comments_and_drop_table_suffix_trigger_rule_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base_models = """
class Workflow(Base):
    __tablename__ = "workflow"
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column()

class WsTable(Base):
    __tablename__ = "live_table"
    __table_args__ = ({"schema": "ws"},)
    id: Mapped[int] = mapped_column(primary_key=True)
    secret: Mapped[str] = mapped_column()
"""
    base, head, drops = _setup_roots(tmp_path, base_models=base_models)
    _write_rev(
        head,
        "r_hard",
        'op.execute("ALTER TABLE ws.live_table DROP COLUMN secret")\n'
        'op.execute("DROP TABLE ws.live_table")\n'
        'op.execute("DROP/**/TABLE workflow")\n'
        'op.execute("ALTER TABLE workflow DROP/*cleanup*/COLUMN title")\n'
        'op.execute(f"DROP TABLE workflow {behavior}")\n'
        'op.execute(f"DROP TABLE workflow, {other}")',
    )
    drops.write_text(
        '[[drop]]\nrevision = "r_hard"\ntable = "scratch"\nreason = "Unrelated."\n',
        encoding="utf-8",
    )

    rc, _, err = _run(base, head, capsys)
    assert rc == 1
    assert "ws.live_table.secret" in err
    assert "base ORM still maps ws.live_table" in err
    assert "base ORM still maps workflow.title" in err
    assert err.count("base ORM still maps workflow ") == 3


@pytest.mark.parametrize(
    "ini_body",
    [
        "[alembic]\nscript_location = alembic\nrecursive_version_locations = true\n",
        "[alembic]\nscript_location = alembic\nversion_locations = alembic/versions:alembic/extra\n",
        "[alembic]\nscript_location = custom_alembic\n",
        "[alembic]\nscript_location = alembic ;extra\n",
    ],
)
def test_unsupported_alembic_ini_fails_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], ini_body: str
) -> None:
    base, head, _ = _setup_roots(tmp_path)
    (head / "alembic.ini").write_text(ini_body, encoding="utf-8")

    rc, _, err = _run(base, head, capsys)
    assert rc == 1
    assert "unsupported" in err


def test_fstring_preserves_static_target_for_rule_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base, head, drops = _setup_roots(tmp_path, base_models=_WORKFLOW_MODEL)
    _write_rev(
        head,
        "r_fstr",
        'note = "cleanup"\n'
        'op.execute(f"ALTER TABLE workflow DROP COLUMN title -- {note}")',
    )
    # An unrelated entry must NOT satisfy a statically readable target in an f-string.
    drops.write_text(
        '[[drop]]\nrevision = "r_fstr"\ntable = "scratch"\n'
        'columns = ["other"]\nreason = "Unrelated."\n',
        encoding="utf-8",
    )

    rc, _, err = _run(base, head, capsys)
    assert rc == 1
    assert "rule 1" in err
    assert "workflow.title" in err


def test_reused_filename_still_scans_new_revision(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base, head, _ = _setup_roots(tmp_path, base_models=_WORKFLOW_MODEL)
    _write_rev(base, "old1", 'op.create_table("ok")', filename="original.py")
    # Head moves old1 to renamed.py and puts a new destructive revision in original.py.
    _write_rev(head, "old1", 'op.create_table("ok")', filename="renamed.py")
    _write_rev(
        head,
        "new1",
        'op.drop_column("workflow", "title")',
        filename="original.py",
    )

    rc, _, err = _run(base, head, capsys)
    assert rc == 1
    assert "rule 1" in err
    assert "new1" in err
    assert "workflow.title" in err


def test_stale_entry_fails_while_historical_entries_pass(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base, head, drops = _setup_roots(tmp_path)
    _write_rev(head, "r4", 'op.drop_column("widget", "gone")')
    drops.write_text(
        '[[drop]]\nrevision = "older_rev"\ntable = "ancient"\nreason = "History."\n\n'
        '[[drop]]\nrevision = "r4"\ntable = "widget"\n'
        'columns = ["gone", "never_dropped"]\nreason = "Stale extra column."\n',
        encoding="utf-8",
    )

    rc, _, err = _run(base, head, capsys)
    assert rc == 1
    assert "stale entry" in err
    assert "widget.never_dropped" in err
    assert "older_rev" not in err


def test_fstring_and_variable_targets_fail_and_respect_rule_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base_models = """
class LiveTable(Base):
    __tablename__ = "live_table"
    id: Mapped[int] = mapped_column(primary_key=True)
"""
    base, head, drops = _setup_roots(tmp_path, base_models=base_models)
    _write_rev(
        head,
        "r5",
        'table = "scratch"\n'
        'op.execute(f"DROP TABLE IF EXISTS {table}")\n'
        'op.drop_column(table, "old_col")',
    )

    rc, _, err = _run(base, head, capsys)
    assert rc == 1
    assert err.count("add an entry naming what this drops") == 2

    # Entry naming a still-mapped table still fails rule 1.
    drops.write_text(
        '[[drop]]\nrevision = "r5"\ntable = "live_table"\nreason = "Still live."\n\n'
        '[[drop]]\nrevision = "r5"\ntable = "scratch"\n'
        'columns = ["old_col"]\nreason = "Old column."\n',
        encoding="utf-8",
    )
    rc, _, err = _run(base, head, capsys)
    assert rc == 1
    assert "rule 1" in err and "live_table" in err

    # Entry naming an unmapped table passes.
    drops.write_text(
        '[[drop]]\nrevision = "r5"\ntable = "scratch"\nreason = "Temp table."\n\n'
        '[[drop]]\nrevision = "r5"\ntable = "scratch"\n'
        'columns = ["old_col"]\nreason = "Old column."\n',
        encoding="utf-8",
    )
    rc, _, err = _run(base, head, capsys)
    assert rc == 0, err


def test_additive_migration_with_downgrade_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base, head, _ = _setup_roots(tmp_path)
    for d in (base, head):
        _write_rev(d, "old1", 'op.drop_table("historical_table")', filename="old1.py")

    _write_rev(
        head,
        "r6",
        'op.create_table("new_table")\n'
        'op.add_column("existing", "new_col")\n'
        'op.alter_column("existing", "new_col", nullable=True)\n'
        'op.execute(\'CREATE INDEX CONCURRENTLY IF NOT EXISTS "ix_new" ON "existing" ("new_col")\')\n'
        "op.execute('DROP INDEX CONCURRENTLY IF EXISTS \"ix_old\"')",
        downgrade_body=(
            'op.drop_column("existing", "new_col")\n'
            'op.drop_table("new_table")\n'
            "op.execute('DROP TABLE IF EXISTS \"new_table\"')"
        ),
        docstring="Docstring mentioning DROP TABLE should not trigger.",
    )

    rc, out, err = _run(base, head, capsys)
    assert rc == 0, err
    assert "1 new revision(s), 0 drop(s)" in out


def test_multi_column_and_multi_table_raw_sql(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base, head, drops = _setup_roots(tmp_path)
    _write_rev(
        head,
        "r7",
        'op.execute("ALTER TABLE t DROP COLUMN IF EXISTS a, DROP COLUMN IF EXISTS b")\n'
        'op.execute("DROP TABLE IF EXISTS t1, t2 CASCADE")',
    )

    rc, _, err = _run(base, head, capsys)
    assert rc == 1
    for target in ("t.a", "t.b", "t1", "t2"):
        assert target in err

    drops.write_text(
        '[[drop]]\nrevision = "r7"\ntable = "t"\ncolumns = ["a", "b"]\nreason = "Gone."\n\n'
        '[[drop]]\nrevision = "r7"\ntable = "t1"\nreason = "Gone."\n\n'
        '[[drop]]\nrevision = "r7"\ntable = "t2"\nreason = "Gone."\n',
        encoding="utf-8",
    )
    rc, _, err = _run(base, head, capsys)
    assert rc == 0, err


def test_parsed_drop_entry_does_not_mask_unparsed_drop(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base, head, drops = _setup_roots(tmp_path)
    _write_rev(head, "r8", 'op.drop_table("known")\nop.drop_table(dynamic_tbl)')
    drops.write_text(
        '[[drop]]\nrevision = "r8"\ntable = "known"\nreason = "Only covers known."\n',
        encoding="utf-8",
    )

    rc, _, err = _run(base, head, capsys)
    assert rc == 1
    assert "add an entry naming what this drops" in err


def test_parse_orm_sources_handles_mixins_explicit_names_schemas_and_relationships() -> (
    None
):
    src = """
class SoftDeleteMixin:
    deleted_at: Mapped[datetime | None] = mapped_column(nullable=True)

class Widget(SoftDeleteMixin, Base):
    __tablename__ = "widget"
    __table_args__ = (UniqueConstraint("id"), {"schema": "ws"})
    id: Mapped[int] = mapped_column(primary_key=True)
    bare_col: Mapped[str]
    renamed = Column("db_col_name", String)
    kw_named: Mapped[str] = mapped_column(String, name="explicit_kw")
    children: Mapped[list["Child"]] = relationship("Child")
"""
    mapped = parse_orm_sources([src])
    assert mapped == {
        "ws.widget": {"deleted_at", "id", "bare_col", "db_col_name", "explicit_kw"}
    }


@pytest.mark.parametrize(
    "src",
    [
        "class M(Base):\n    __tablename__ = TABLE_VAR\n",
        'class M(Base):\n    __tablename__ = "t"\n    __table_args__ = {"schema": SCHEMA_VAR}\n',
    ],
)
def test_parse_orm_sources_rejects_non_literal_tablename_or_schema(src: str) -> None:
    with pytest.raises(ValueError, match="string literal"):
        parse_orm_sources([src])


@pytest.mark.parametrize(
    "raw",
    [
        {"revision": "r1", "table": "t", "columns": ["a"]},
        {"revision": "r1", "table": "t", "columns": ["a"], "reason": " "},
        {"revision": "r1", "table": "t", "columns": [], "reason": "x"},
        {"revision": "r1", "table": "t", "columns": [" "], "reason": "x"},
        {"revision": "r1", "table": "t", "columns": "a", "reason": "x"},
        {"revision": "r1", "table": "t", "reason": "x", "column": "a"},
        {"revision": "r1", "table": "ws.", "reason": "x"},
        {"table": "t", "reason": "x"},
    ],
)
def test_parse_entries_rejects_malformed_entries(raw: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        parse_entries({"drop": [raw]})


def test_parse_entries_rejects_unknown_top_level_keys() -> None:
    with pytest.raises(ValueError):
        parse_entries({"drops": []})


def test_quoted_comma_table_and_multiline_unicode_ident_line_numbers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base_models = """
class CommaTable(Base):
    __tablename__ = "live,archive"
    id: Mapped[int] = mapped_column(primary_key=True)

class Workflow(Base):
    __tablename__ = "workflow"
    id: Mapped[int] = mapped_column(primary_key=True)
"""
    base, head, drops = _setup_roots(tmp_path, base_models=base_models)
    _write_rev(
        head,
        "r_comma",
        "op.execute('DROP TABLE \"live,archive\"')\n"
        'op.execute(\n    """SELECT U&"a\\nb";\nDROP TABLE workflow"""\n)',
    )
    drops.write_text(
        '[[drop]]\nrevision = "r_comma"\ntable = "scratch"\nreason = "Unrelated."\n',
        encoding="utf-8",
    )

    rc, _, err = _run(base, head, capsys)
    assert rc == 1
    assert "base ORM still maps live,archive " in err
    assert "base ORM still maps workflow " in err
    # Ensure multiline U&"a\nb" does not shift the subsequent DROP TABLE line number.
    assert ":11 [r_comma] (SQL DROP TABLE): rule 1, base ORM still maps workflow" in err

    # Unparseable SQL with a destructive keyword must fail closed asking for an entry.
    _write_rev(head, "r_bad_sql", 'op.execute("DROP TABLE ???")')
    rc, _, err = _run(base, head, capsys)
    assert rc == 1
    assert "add an entry naming what this drops" in err


def test_percent_and_dot_format_sql_without_column_keyword_are_flagged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base, head, drops = _setup_roots(tmp_path, base_models=_WORKFLOW_MODEL)
    _write_rev(
        head,
        "r_fmt",
        'op.execute("ALTER TABLE %s DROP %s" % (t, c))\n'
        'op.execute("ALTER TABLE %(tbl)s DROP %(col)s" % {"tbl": t, "col": c})\n'
        'op.execute("ALTER TABLE {} RENAME {} TO {}".format(t, a, b))\n'
        'op.execute("ALTER TABLE {t} RENAME {a} TO {b}".format(t=t, a=a, b=b))\n'
        'op.execute("ALTER TABLE workflow DROP %s" % c)',
    )
    rc, _, err = _run(base, head, capsys)
    assert rc == 1
    assert err.count("add an entry naming what this drops") == 5

    # Entry naming a live column on workflow must still fail Rule 1.
    drops.write_text(
        '[[drop]]\nrevision = "r_fmt"\ntable = "workflow"\n'
        'columns = ["title"]\nreason = "Still live."\n',
        encoding="utf-8",
    )
    rc, _, err = _run(base, head, capsys)
    assert rc == 1
    assert "rule 1" in err and "workflow.title" in err

    # Unmapped entries satisfy all 4 dynamic-table drops, while static workflow still requires workflow.
    drops.write_text(
        '[[drop]]\nrevision = "r_fmt"\ntable = "scratch"\n'
        'columns = ["old_col"]\nreason = "Retired."\n\n'
        '[[drop]]\nrevision = "r_fmt"\ntable = "workflow"\n'
        'columns = ["retired_col"]\nreason = "Retired."\n',
        encoding="utf-8",
    )
    rc, _, err = _run(base, head, capsys)
    assert rc == 0, err


def test_event_queue_versions_directory_is_scanned_for_rule_1_and_rule_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base, head, drops = _setup_roots(tmp_path)
    eq_model = base / "tracecat" / "db" / "event_queue" / "models.py"
    eq_model.parent.mkdir(parents=True)
    eq_model.write_text(
        "class EventReceiver(EventQueueBase):\n"
        '    __tablename__ = "event_receiver"\n'
        "    id: Mapped[int] = mapped_column(primary_key=True)\n"
        "    last_n: Mapped[int] = mapped_column()\n",
        encoding="utf-8",
    )
    (head / "alembic_event_queue.ini").write_text(
        "[alembic]\nscript_location = alembic_event_queue\n",
        encoding="utf-8",
    )
    eq_versions = head / "alembic_event_queue" / "versions"
    eq_versions.mkdir(parents=True)
    (eq_versions / "eq0001_drop_live.py").write_text(
        'revision: str = "eq0001"\n'
        "down_revision: str | None = None\n\n"
        "def upgrade() -> None:\n"
        '    op.drop_column("event_receiver", "last_n")\n\n'
        "def downgrade() -> None:\n"
        "    pass\n",
        encoding="utf-8",
    )

    # Rule 1 catches dropping a live event queue column even when base lacks alembic_event_queue/.
    rc, _, err = _run(base, head, capsys)
    assert rc == 1
    assert "rule 1" in err
    assert "event_receiver.last_n" in err

    # Dropping an unmapped event queue column requires a drops.toml entry (Rule 2).
    (eq_versions / "eq0001_drop_live.py").write_text(
        'revision: str = "eq0001"\n'
        "down_revision: str | None = None\n\n"
        "def upgrade() -> None:\n"
        '    op.drop_column("event_receiver", "retired_col")\n\n'
        "def downgrade() -> None:\n"
        "    pass\n",
        encoding="utf-8",
    )
    rc, _, err = _run(base, head, capsys)
    assert rc == 1
    assert "rule 2" in err
    assert "event_receiver.retired_col" in err

    drops.write_text(
        '[[drop]]\nrevision = "eq0001"\ntable = "event_receiver"\n'
        'columns = ["retired_col"]\nreason = "Removed in prior release."\n',
        encoding="utf-8",
    )
    rc, _, err = _run(base, head, capsys)
    assert rc == 0, err
