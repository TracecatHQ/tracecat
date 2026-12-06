"""Tests for the ``agent_session_history`` checkpoint partial index migration."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Iterator

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Engine, Index, create_engine, text
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG
from tracecat.db.models import Base

MIGRATION_REVISION = "18cf609a1822"
PREVIOUS_REVISION = "a9c3e5f17b24"
INDEX_NAME = "ix_agent_session_history_checkpoint"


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
    name = f"test_checkpoint_idx_{uuid.uuid4().hex[:8]}"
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


def _only_agent_session_history(
    _object: object,
    name: str | None,
    type_: str,
    _reflected: bool,
    _compare_to: object,
) -> bool:
    return type_ != "table" or name == "agent_session_history"


def _checkpoint_index_diffs(engine: Engine) -> list[object]:
    """Autogenerate diffs naming the checkpoint index on ``agent_session_history``."""
    with engine.connect() as conn:
        context = MigrationContext.configure(
            conn, opts={"include_object": _only_agent_session_history}
        )
        diffs = compare_metadata(context, Base.metadata)
    return [
        diff
        for diff in diffs
        if len(diff) > 1 and isinstance(diff[1], Index) and diff[1].name == INDEX_NAME
    ]


def _index_state(engine: Engine) -> tuple[int, bool] | None:
    """Return ``(oid, indisvalid)`` for the checkpoint index, or ``None``."""
    with engine.connect() as conn:
        row = conn.execute(
            text(
                """
                SELECT c.oid::int, i.indisvalid
                FROM pg_index i
                JOIN pg_class c ON c.oid = i.indexrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public'
                  AND c.relname = :index_name
                """
            ),
            {"index_name": INDEX_NAME},
        ).one_or_none()
    if row is None:
        return None
    return (int(row[0]), bool(row[1]))


def test_upgrade_matches_model_recovers_invalid_index_and_downgrades(
    db_url: str,
) -> None:
    engine = create_engine(db_url, poolclass=NullPool)
    try:
        assert _index_state(engine) is None
        assert _checkpoint_index_diffs(engine)

        # Normal upgrade creates a valid partial index with zero model drift.
        _alembic(db_url, "upgrade", MIGRATION_REVISION)
        state = _index_state(engine)
        assert state is not None and state[1] is True
        assert _checkpoint_index_diffs(engine) == []

        # Downgrade drops the index cleanly.
        _alembic(db_url, "downgrade", PREVIOUS_REVISION)
        assert _index_state(engine) is None

        # Retry after a failed concurrent build (indisvalid = false) drops and
        # rebuilds a valid index instead of adopting the invalid one.
        with engine.begin() as conn:
            conn.execute(
                text(
                    f'CREATE INDEX "{INDEX_NAME}" '
                    "ON agent_session_history (session_id, surrogate_id DESC) "
                    "WHERE content ? 'v' AND content->>'t' = 'index'"
                )
            )
            conn.execute(
                text(
                    "UPDATE pg_index SET indisvalid = false "
                    "WHERE indexrelid = to_regclass(:name)"
                ),
                {"name": f"public.{INDEX_NAME}"},
            )
        invalid_state = _index_state(engine)
        assert invalid_state is not None and invalid_state[1] is False

        _alembic(db_url, "upgrade", MIGRATION_REVISION)
        rebuilt_state = _index_state(engine)
        assert rebuilt_state is not None
        assert rebuilt_state[1] is True
        assert rebuilt_state[0] != invalid_state[0]

        # A pre-existing valid index is preserved by IF NOT EXISTS.
        _alembic(db_url, "downgrade", PREVIOUS_REVISION)
        with engine.begin() as conn:
            conn.execute(
                text(
                    f'CREATE INDEX "{INDEX_NAME}" '
                    "ON agent_session_history (session_id, surrogate_id DESC) "
                    "WHERE content ? 'v' AND content->>'t' = 'index'"
                )
            )
        prebuilt_state = _index_state(engine)
        assert prebuilt_state is not None and prebuilt_state[1] is True

        _alembic(db_url, "upgrade", MIGRATION_REVISION)
        kept_state = _index_state(engine)
        assert kept_state == prebuilt_state
    finally:
        engine.dispose()


def test_read_checkpoint_uses_partial_index_under_rls(db_url: str) -> None:
    _alembic(db_url, "upgrade", MIGRATION_REVISION)
    engine = create_engine(db_url, poolclass=NullPool)
    rls_role = f"rls_cp_test_{uuid.uuid4().hex[:8]}"
    org_id = uuid.uuid4()
    ws_id = uuid.uuid4()
    other_ws_id = uuid.uuid4()
    session_id = uuid.uuid4()
    other_session_id = uuid.uuid4()

    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO organization (id, name, slug, is_active) "
                    "VALUES (:id, 'test-org', :slug, true)"
                ),
                {"id": org_id, "slug": f"test-org-{org_id.hex[:8]}"},
            )
            conn.execute(
                text(
                    "INSERT INTO workspace (id, organization_id, name) "
                    "VALUES (:ws1, :org, 'ws-1'), (:ws2, :org, 'ws-2')"
                ),
                {"ws1": ws_id, "ws2": other_ws_id, "org": org_id},
            )
            conn.execute(
                text(
                    "INSERT INTO agent_session (id, workspace_id, title, entity_type, entity_id) "
                    "VALUES (:s1, :ws1, 's1', 'chat', gen_random_uuid()), "
                    "(:s2, :ws2, 's2', 'chat', gen_random_uuid())"
                ),
                {
                    "s1": session_id,
                    "ws1": ws_id,
                    "s2": other_session_id,
                    "ws2": other_ws_id,
                },
            )
            conn.execute(
                text(
                    """
                    INSERT INTO agent_session_history (id, session_id, workspace_id, content, kind)
                    SELECT
                        gen_random_uuid(),
                        :session_id,
                        :workspace_id,
                        jsonb_build_object('v', 1, 't', 'entry', 'seq', g),
                        'internal'
                    FROM generate_series(1, 2000) AS g
                    """
                ),
                {"session_id": session_id, "workspace_id": ws_id},
            )
            conn.execute(
                text(
                    """
                    INSERT INTO agent_session_history (id, session_id, workspace_id, content, kind)
                    VALUES
                        (gen_random_uuid(), :s1, :ws1, '{"v": 1, "t": "index", "seq": 2000}'::jsonb, 'internal'),
                        (gen_random_uuid(), :s2, :ws2, '{"v": 1, "t": "index", "seq": 1}'::jsonb, 'internal')
                    """
                ),
                {
                    "s1": session_id,
                    "ws1": ws_id,
                    "s2": other_session_id,
                    "ws2": other_ws_id,
                },
            )
            conn.execute(text("ANALYZE agent_session_history"))
            conn.execute(text(f'CREATE ROLE "{rls_role}" NOSUPERUSER NOBYPASSRLS'))
            conn.execute(text(f'GRANT USAGE ON SCHEMA public TO "{rls_role}"'))
            conn.execute(text(f'GRANT SELECT ON agent_session_history TO "{rls_role}"'))

        with engine.begin() as conn:
            conn.execute(text(f'SET LOCAL ROLE "{rls_role}"'))
            conn.execute(
                text("SELECT set_config('app.current_workspace_id', :ws, true)"),
                {"ws": str(ws_id)},
            )
            plan_lines = [
                str(row[0])
                for row in conn.execute(
                    text(
                        """
                        EXPLAIN (ANALYZE, BUFFERS)
                        SELECT surrogate_id, content, raw_session_line
                        FROM agent_session_history
                        WHERE session_id = :session_id AND workspace_id = :workspace_id
                          AND content ? 'v' AND content->>'t' = 'index'
                        ORDER BY surrogate_id DESC
                        LIMIT 1
                        """
                    ),
                    {"session_id": session_id, "workspace_id": ws_id},
                ).all()
            ]
            plan = "\n".join(plan_lines)
            assert f"Index Scan using {INDEX_NAME}" in plan, plan

            # RLS still hides checkpoints belonging to another workspace.
            cross_ws_rows = conn.execute(
                text(
                    """
                    SELECT count(*)
                    FROM agent_session_history
                    WHERE session_id = :other_session_id
                      AND content ? 'v' AND content->>'t' = 'index'
                    """
                ),
                {"other_session_id": other_session_id},
            ).scalar_one()
            assert cross_ws_rows == 0
    finally:
        with engine.begin() as conn:
            role_exists = conn.execute(
                text("SELECT 1 FROM pg_roles WHERE rolname = :role"),
                {"role": rls_role},
            ).scalar()
            if role_exists:
                conn.execute(
                    text(f'REVOKE ALL ON agent_session_history FROM "{rls_role}"')
                )
                conn.execute(text(f'REVOKE USAGE ON SCHEMA public FROM "{rls_role}"'))
                conn.execute(text(f'DROP ROLE "{rls_role}"'))
        engine.dispose()
