"""Tests for the case triage tables migration (``a375fb7716e0``)."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Iterator

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Engine, create_engine, inspect, text
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG
from tracecat.db.models import Base

MIGRATION_REVISION = "a375fb7716e0"
PREVIOUS_REVISION = "a4c81f7e2d96"
CARDS_REVISION = "a3e10b19b847"
CUT_OFFS_REVISION = "c41d7e5a9b02"
TRIAGE_TABLES = frozenset(
    {
        "case_triage_settings",
        "case_triage",
        "case_triage_tool_call",
        "case_hypothesis",
        "case_hypothesis_tool_call",
    }
)


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """Disable MinIO-dependent workflow bucket setup for migration tests."""
    yield


def _alembic(db_url: str, *args: str) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        env={**os.environ, "TRACECAT__DB_URI": db_url},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"alembic {' '.join(args)} failed:\n{result.stdout}\n{result.stderr}"
    )


@pytest.fixture(scope="module")
def db_url() -> Iterator[str]:
    """A fresh database migrated to the revision before this one."""
    admin = create_engine(
        TEST_DB_CONFIG.sys_url_sync, isolation_level="AUTOCOMMIT", poolclass=NullPool
    )
    name = f"test_case_triage_{uuid.uuid4().hex[:8]}"
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        url = TEST_DB_CONFIG.test_url_sync.replace(TEST_DB_CONFIG.test_db_name, name)
        _alembic(url, "upgrade", PREVIOUS_REVISION)
        yield url
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def _only_triage_tables(
    _object: object,
    name: str | None,
    type_: str,
    _reflected: bool,
    _compare_to: object,
) -> bool:
    return type_ != "table" or name in TRIAGE_TABLES


def _model_diffs(engine: Engine) -> list[object]:
    """Autogenerate diffs between the triage tables and their models."""
    with engine.connect() as conn:
        context = MigrationContext.configure(
            conn, opts={"include_object": _only_triage_tables}
        )
        return list(compare_metadata(context, Base.metadata))


def _triage_tables(engine: Engine) -> set[str]:
    return set(TRIAGE_TABLES) & set(inspect(engine).get_table_names())


def _seed_case(engine: Engine) -> dict[str, uuid.UUID]:
    """A workspace with one case, hypothesis and cited tool call, as the owner."""
    ids = {
        key: uuid.uuid4()
        for key in (
            "org",
            "workspace",
            "case",
            "hypothesis",
            "session",
            "call",
        )
    }
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO organization (id, name, slug, is_active) "
                "VALUES (:org, 'test-org', :slug, true)"
            ),
            {"org": ids["org"], "slug": f"test-org-{ids['org'].hex[:8]}"},
        )
        conn.execute(
            text(
                "INSERT INTO workspace (id, organization_id, name) "
                "VALUES (:workspace, :org, 'ws')"
            ),
            ids,
        )
        conn.execute(
            text(
                'INSERT INTO "case" (id, workspace_id, summary, description, '
                "status, priority, severity) VALUES (:case, :workspace, 'Alert', "
                "'', 'NEW', 'MEDIUM', 'MEDIUM')"
            ),
            ids,
        )
        conn.execute(
            text(
                "INSERT INTO case_hypothesis (id, workspace_id, case_id, title, "
                "statement, explanation, kind, status, source) VALUES (:hypothesis, "
                ":workspace, :case, 'Theft', '', '', 'malicious', 'open', 'agent')"
            ),
            ids,
        )
        conn.execute(
            text(
                "INSERT INTO agent_session (id, workspace_id, title, entity_type, "
                "entity_id) VALUES (:session, :workspace, 'Triage', 'case', :case)"
            ),
            ids,
        )
        conn.execute(text(_INSERT_CALL), {**ids, "id": ids["call"]})
        conn.execute(text(_INSERT_CITATION), {**ids, "id": uuid.uuid4()})
    return ids


_INSERT_CALL = (
    "INSERT INTO case_triage_tool_call (id, workspace_id, case_id, "
    "agent_session_id, seq, tool_name, arguments, status, result_kind, "
    "started_at) VALUES (:id, :workspace, :case, :session, 1, "
    "'mcp__siem__search', '{}', 'completed', 'empty', now())"
)
_INSERT_CITATION = (
    "INSERT INTO case_hypothesis_tool_call (id, workspace_id, hypothesis_id, "
    "tool_call_id, position, stance, result_summary, highlights) VALUES (:id, "
    ":workspace, :hypothesis, :call, 0, 'supports', '', '[]')"
)


def test_upgrade_matches_the_models_and_downgrade_removes_the_tables(
    db_url: str,
) -> None:
    engine = create_engine(db_url, poolclass=NullPool)
    try:
        assert _triage_tables(engine) == set()

        _alembic(db_url, "upgrade", MIGRATION_REVISION)
        assert _triage_tables(engine) == TRIAGE_TABLES
        with engine.connect() as conn:
            unprotected = conn.execute(
                text(
                    "SELECT relname FROM pg_class WHERE relname = ANY(:tables) "
                    "AND relkind = 'r' AND NOT relrowsecurity"
                ),
                {"tables": sorted(TRIAGE_TABLES)},
            ).all()
        assert unprotected == []

        ids = _seed_case(engine)
        # One call per position in a run, and one citation per hypothesis and call.
        for statement in (_INSERT_CALL, _INSERT_CITATION):
            with pytest.raises(Exception, match="uq_case_"), engine.begin() as conn:
                conn.execute(text(statement), {**ids, "id": uuid.uuid4()})
        # Citations go with their tool call, and calls with their run.
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM agent_session WHERE id = :session"), ids)
            remaining = conn.execute(
                text(
                    "SELECT (SELECT count(*) FROM case_triage_tool_call) + "
                    "(SELECT count(*) FROM case_hypothesis_tool_call)"
                )
            ).scalar_one()
        assert remaining == 0

        _alembic(db_url, "downgrade", PREVIOUS_REVISION)
        assert _triage_tables(engine) == set()
        _alembic(db_url, "upgrade", MIGRATION_REVISION)
        assert _triage_tables(engine) == TRIAGE_TABLES
    finally:
        engine.dispose()


def test_verdict_cut_offs_migration_backfills_the_pick_and_reverses(
    db_url: str,
) -> None:
    engine = create_engine(db_url, poolclass=NullPool)
    try:
        _alembic(db_url, "upgrade", CARDS_REVISION)
        ids = _seed_case(engine)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO case_triage (id, workspace_id, case_id, status, "
                    "trigger, triage_verdict) VALUES (:id, :workspace, :case, "
                    "'completed', 'case_created', 'true_positive')"
                ),
                {**ids, "id": uuid.uuid4()},
            )
            conn.execute(
                text(
                    "INSERT INTO case_triage_settings (id, workspace_id) "
                    "VALUES (:id, :workspace)"
                ),
                {**ids, "id": uuid.uuid4()},
            )

        _alembic(db_url, "upgrade", CUT_OFFS_REVISION)
        assert _model_diffs(engine) == []
        with engine.connect() as conn:
            saved = conn.execute(
                text("SELECT triage_class, needs_review FROM case_triage")
            ).one()
            settings = conn.execute(
                text(
                    "SELECT malicious_min_confidence_bps, benign_min_confidence_bps, "
                    "needs_review_verdicts FROM case_triage_settings"
                )
            ).one()
        # The verdict saved before was the pick itself.
        assert tuple(saved) == ("malicious", False)
        assert tuple(settings) == (9000, 9000, ["suspicious", "unknown"])
        for column in ("malicious_min_confidence_bps", "benign_min_confidence_bps"):
            with pytest.raises(Exception, match="_range"), engine.begin() as conn:
                conn.execute(text(f"UPDATE case_triage_settings SET {column} = 4999"))

        _alembic(db_url, "downgrade", CARDS_REVISION)
        columns = {c["name"] for c in inspect(engine).get_columns("case_triage")}
        assert "triage_class" not in columns
        _alembic(db_url, "upgrade", CUT_OFFS_REVISION)
        assert _model_diffs(engine) == []
    finally:
        engine.dispose()
