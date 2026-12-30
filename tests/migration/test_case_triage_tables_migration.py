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
TRIAGE_TABLES = frozenset(
    {
        "case_triage_settings",
        "hypothesis_card",
        "case_triage",
        "case_hypothesis",
        "case_intent",
        "case_triage_query",
        "case_fact",
        "case_assessment",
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
    """A workspace with one case, hypothesis and fact, inserted as the owner."""
    ids = {
        key: uuid.uuid4() for key in ("org", "workspace", "case", "hypothesis", "fact")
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
                "statement, kind, status, source) VALUES (:hypothesis, :workspace, "
                ":case, 'Theft', '', 'malicious', 'open', 'agent')"
            ),
            ids,
        )
        conn.execute(text(_INSERT_FACT), {**ids, "id": ids["fact"]})
        conn.execute(text(_INSERT_ASSESSMENT), {**ids, "id": uuid.uuid4()})
    return ids


_INSERT_FACT = (
    "INSERT INTO case_fact (id, workspace_id, case_id, statement, citation_type, "
    "citation_ref, citation_key) VALUES (:id, :workspace, :case, 'A field', "
    "'payload_path', '$.a', 'payload_path:$.a')"
)
_INSERT_ASSESSMENT = (
    "INSERT INTO case_assessment (id, workspace_id, case_id, fact_id, "
    "hypothesis_id, stance, level, reasoning) VALUES (:id, :workspace, :case, "
    ":fact, :hypothesis, 'supports', 'high', '')"
)


def test_upgrade_matches_the_models_and_downgrade_removes_the_tables(
    db_url: str,
) -> None:
    engine = create_engine(db_url, poolclass=NullPool)
    try:
        assert _triage_tables(engine) == set()

        _alembic(db_url, "upgrade", MIGRATION_REVISION)
        assert _triage_tables(engine) == TRIAGE_TABLES
        assert "case_observation" not in inspect(engine).get_table_names()
        assert _model_diffs(engine) == []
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
        # One fact per citation, and one assessment per fact and hypothesis.
        for statement in (_INSERT_FACT, _INSERT_ASSESSMENT):
            with pytest.raises(Exception, match="uq_case_"), engine.begin() as conn:
                conn.execute(text(statement), {**ids, "id": uuid.uuid4()})
        # Assessments go with their fact.
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM case_fact WHERE id = :fact"), ids)
            remaining = conn.execute(
                text("SELECT count(*) FROM case_assessment")
            ).scalar_one()
        assert remaining == 0

        _alembic(db_url, "downgrade", PREVIOUS_REVISION)
        assert _triage_tables(engine) == set()
        _alembic(db_url, "upgrade", MIGRATION_REVISION)
        assert _triage_tables(engine) == TRIAGE_TABLES
    finally:
        engine.dispose()
