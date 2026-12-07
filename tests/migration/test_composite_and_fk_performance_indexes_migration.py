"""Tests for the composite and foreign-key performance index migration."""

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

MIGRATION_REVISION = "81414d53d4b6"
PREVIOUS_REVISION = "ac95f89a8d1d"
TABLES = frozenset(
    {
        "agent_session_history",
        "agent_session",
        "workflow",
        "case_dropdown_option",
        "oauth_account",
        "access_token",
    }
)
INDEX_NAMES = (
    "ix_agent_session_history_session_id_surrogate_id",
    "ix_agent_session_root_workspace_created_at_id",
    "ix_agent_session_root_workspace_updated_at_id",
    "ix_workflow_workspace_folder_created_at_id",
    "ix_workflow_workspace_created_at_id",
    "ix_case_dropdown_option_definition_id_position",
    "ix_oauth_account_user_id",
    "ix_access_token_user_id",
)
INDEX_NAME_SET = frozenset(INDEX_NAMES)


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """Disable MinIO-dependent workflow bucket setup for migration tests."""
    yield


def _alembic(db_url: str, *args: str) -> str:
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
    return result.stdout


@pytest.fixture(scope="module")
def db_url() -> Iterator[str]:
    """A fresh database migrated to the revision before this one."""
    admin = create_engine(
        TEST_DB_CONFIG.sys_url_sync, isolation_level="AUTOCOMMIT", poolclass=NullPool
    )
    name = f"test_perf_idx_{uuid.uuid4().hex[:8]}"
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


def _only_target_tables(
    _object: object,
    name: str | None,
    type_: str,
    _reflected: bool,
    _compare_to: object,
) -> bool:
    return type_ != "table" or name in TABLES


def _target_index_diffs(engine: Engine) -> list[object]:
    """Autogenerate diffs naming any of the indexes added by this migration."""
    with engine.connect() as conn:
        context = MigrationContext.configure(
            conn, opts={"include_object": _only_target_tables}
        )
        diffs = compare_metadata(context, Base.metadata)
    return [
        diff
        for diff in diffs
        if len(diff) > 1
        and isinstance(diff[1], Index)
        and diff[1].name in INDEX_NAME_SET
    ]


def _index_states(engine: Engine) -> dict[str, tuple[int, bool]]:
    """Return ``{index_name: (oid, indisvalid)}`` for target indexes in ``public``."""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                """
                SELECT c.relname, c.oid::int, i.indisvalid
                FROM pg_index i
                JOIN pg_class c ON c.oid = i.indexrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public'
                  AND c.relname = ANY(:index_names)
                """
            ),
            {"index_names": list(INDEX_NAMES)},
        ).all()
    return {str(row[0]): (int(row[1]), bool(row[2])) for row in rows}


def test_offline_sql_generation() -> None:
    upgrade_sql = _alembic(
        "postgresql+psycopg://postgres:postgres@localhost:5432/postgres",
        "upgrade",
        f"{PREVIOUS_REVISION}:{MIGRATION_REVISION}",
        "--sql",
    )
    assert "SET lock_timeout = '10s';" in upgrade_sql
    assert "RESET lock_timeout;" in upgrade_sql
    for name in INDEX_NAMES:
        assert f'CREATE INDEX CONCURRENTLY IF NOT EXISTS "{name}"' in upgrade_sql

    downgrade_sql = _alembic(
        "postgresql+psycopg://postgres:postgres@localhost:5432/postgres",
        "downgrade",
        f"{MIGRATION_REVISION}:{PREVIOUS_REVISION}",
        "--sql",
    )
    assert "SET lock_timeout = '10s';" in downgrade_sql
    assert "RESET lock_timeout;" in downgrade_sql
    for name in INDEX_NAMES:
        assert f'DROP INDEX CONCURRENTLY IF EXISTS "{name}"' in downgrade_sql


def test_upgrade_matches_model_recovers_invalid_index_and_downgrades(
    db_url: str,
) -> None:
    engine = create_engine(db_url, poolclass=NullPool)
    try:
        assert _index_states(engine) == {}
        assert len(_target_index_diffs(engine)) == len(INDEX_NAMES)

        # Normal upgrade creates all 8 valid indexes with zero model drift.
        _alembic(db_url, "upgrade", MIGRATION_REVISION)
        states = _index_states(engine)
        assert set(states) == INDEX_NAME_SET
        assert all(valid for _, valid in states.values())
        assert _target_index_diffs(engine) == []

        # Downgrade drops all 8 indexes cleanly.
        _alembic(db_url, "downgrade", PREVIOUS_REVISION)
        assert _index_states(engine) == {}

        # Retry after a partial failure: one pre-existing valid index is kept
        # via IF NOT EXISTS, while an invalid index (indisvalid = false) is
        # dropped and rebuilt with a fresh OID.
        kept_name = "ix_oauth_account_user_id"
        invalid_name = "ix_agent_session_history_session_id_surrogate_id"
        with engine.begin() as conn:
            conn.execute(text(f'CREATE INDEX "{kept_name}" ON oauth_account (user_id)'))
            conn.execute(
                text(
                    f'CREATE INDEX "{invalid_name}" '
                    "ON agent_session_history (session_id, surrogate_id)"
                )
            )
            conn.execute(
                text(
                    "UPDATE pg_index SET indisvalid = false "
                    "WHERE indexrelid = to_regclass(:name)"
                ),
                {"name": f"public.{invalid_name}"},
            )
        pre_states = _index_states(engine)
        assert pre_states[kept_name][1] is True
        assert pre_states[invalid_name][1] is False

        _alembic(db_url, "upgrade", MIGRATION_REVISION)
        post_states = _index_states(engine)
        assert set(post_states) == INDEX_NAME_SET
        assert all(valid for _, valid in post_states.values())
        assert post_states[kept_name] == pre_states[kept_name]
        assert post_states[invalid_name][0] != pre_states[invalid_name][0]
    finally:
        engine.dispose()


def test_queries_use_new_indexes(db_url: str) -> None:
    _alembic(db_url, "upgrade", MIGRATION_REVISION)
    engine = create_engine(db_url, poolclass=NullPool)
    rls_role = f"rls_perf_idx_{uuid.uuid4().hex[:8]}"
    org_id = uuid.uuid4()
    ws_id = uuid.uuid4()
    other_ws_id = uuid.uuid4()
    folder_id = uuid.uuid4()
    session_id = uuid.uuid4()
    user_id = uuid.uuid4()
    defn_id = uuid.uuid4()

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
                    """
                    INSERT INTO "user" (id, email, hashed_password, role, is_active, is_superuser, is_verified)
                    SELECT
                        CASE WHEN g = 1 THEN :target_user ELSE gen_random_uuid() END,
                        'user_' || g || '@example.com',
                        'hash',
                        'BASIC',
                        true,
                        false,
                        true
                    FROM generate_series(1, 500) AS g
                    """
                ),
                {"target_user": user_id},
            )
            conn.execute(
                text(
                    """
                    INSERT INTO oauth_account (id, user_id, oauth_name, access_token, account_id, account_email)
                    SELECT
                        gen_random_uuid(),
                        u.id,
                        'google',
                        'tok_' || row_number() OVER (),
                        'acc_' || row_number() OVER (),
                        u.email
                    FROM "user" u
                    CROSS JOIN generate_series(1, 3) AS g
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO access_token (token, user_id, created_at, id)
                    SELECT
                        substr(md5(u.id::text || '-' || g::text), 1, 32),
                        u.id,
                        now() - (g || ' minutes')::interval,
                        gen_random_uuid()
                    FROM "user" u
                    CROSS JOIN generate_series(1, 3) AS g
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO agent_session (
                        id, workspace_id, title, entity_type, entity_id,
                        spawned_by_session_id, created_at, updated_at
                    )
                    VALUES (:target_session, :ws1, 'target-session', 'chat', gen_random_uuid(), NULL, now(), now())
                    """
                ),
                {"target_session": session_id, "ws1": ws_id},
            )
            conn.execute(
                text(
                    """
                    INSERT INTO agent_session (
                        id, workspace_id, title, entity_type, entity_id,
                        spawned_by_session_id, created_at, updated_at
                    )
                    SELECT
                        gen_random_uuid(),
                        CASE WHEN g <= 2500 THEN :ws1 ELSE :ws2 END,
                        'session-' || g,
                        'chat',
                        gen_random_uuid(),
                        CASE WHEN g <= 500 THEN :target_session ELSE NULL END,
                        now() - (g || ' seconds')::interval,
                        now() - ((5001 - g) || ' seconds')::interval
                    FROM generate_series(1, 5000) AS g
                    """
                ),
                {"target_session": session_id, "ws1": ws_id, "ws2": other_ws_id},
            )
            # 20,000 history rows across 100 interleaved sessions (200 rows per
            # session, scattered across heap pages) plus 500 trailing rows for
            # other sessions so tail/max lookups pick the composite index over
            # pk_agent_session_history and single-column session_id scans.
            conn.execute(
                text(
                    """
                    WITH sessions AS (
                        SELECT id, workspace_id, row_number() OVER () - 1 AS rn
                        FROM (
                            SELECT :session_id AS id, :ws1 AS workspace_id
                            UNION ALL
                            SELECT id, workspace_id
                            FROM agent_session
                            WHERE id <> :session_id
                            LIMIT 99
                        ) s
                    )
                    INSERT INTO agent_session_history (id, session_id, workspace_id, content, kind)
                    SELECT
                        gen_random_uuid(),
                        s.id,
                        s.workspace_id,
                        jsonb_build_object('v', 1, 't', 'entry', 'seq', g),
                        'internal'
                    FROM generate_series(1, 20000) AS g
                    JOIN sessions s ON s.rn = (g % 100)
                    """
                ),
                {"session_id": session_id, "ws1": ws_id},
            )
            conn.execute(
                text(
                    """
                    WITH other_sessions AS (
                        SELECT id, workspace_id, row_number() OVER () - 1 AS rn
                        FROM agent_session
                        WHERE id <> :session_id
                        LIMIT 99
                    )
                    INSERT INTO agent_session_history (id, session_id, workspace_id, content, kind)
                    SELECT
                        gen_random_uuid(),
                        s.id,
                        s.workspace_id,
                        jsonb_build_object('v', 1, 't', 'entry', 'seq', g),
                        'internal'
                    FROM generate_series(1, 500) AS g
                    JOIN other_sessions s ON s.rn = (g % 99)
                    """
                ),
                {"session_id": session_id},
            )
            conn.execute(
                text(
                    "INSERT INTO workflow_folder (id, workspace_id, name, path) "
                    "VALUES (:folder_id, :ws1, 'folder-1', '/folder-1/')"
                ),
                {"folder_id": folder_id, "ws1": ws_id},
            )
            conn.execute(
                text(
                    """
                    INSERT INTO workflow (
                        id, workspace_id, folder_id, title, description, status,
                        trigger_position_x, trigger_position_y, graph_version,
                        viewport_x, viewport_y, viewport_zoom,
                        created_at, updated_at
                    )
                    SELECT
                        gen_random_uuid(),
                        CASE WHEN g <= 1500 THEN :ws1 ELSE :ws2 END,
                        CASE WHEN g <= 400 THEN :folder_id ELSE NULL END,
                        'wf-' || g,
                        'desc',
                        'offline',
                        0.0, 0.0, 1,
                        0.0, 0.0, 1.0,
                        now() - (g || ' seconds')::interval,
                        now() - (g || ' seconds')::interval
                    FROM generate_series(1, 4000) AS g
                    """
                ),
                {"ws1": ws_id, "ws2": other_ws_id, "folder_id": folder_id},
            )
            conn.execute(
                text(
                    """
                    INSERT INTO case_dropdown_definition (
                        id, workspace_id, name, ref, is_ordered, position, required_on_closure
                    )
                    SELECT
                        CASE WHEN g = 1 THEN :target_defn ELSE gen_random_uuid() END,
                        :ws1,
                        'dropdown-' || g,
                        'dropdown_' || g,
                        false,
                        g,
                        false
                    FROM generate_series(1, 300) AS g
                    """
                ),
                {"target_defn": defn_id, "ws1": ws_id},
            )
            conn.execute(
                text(
                    """
                    INSERT INTO case_dropdown_option (id, definition_id, label, ref, position)
                    SELECT
                        gen_random_uuid(),
                        d.id,
                        'opt-' || g,
                        'opt_' || g,
                        g
                    FROM case_dropdown_definition d
                    CROSS JOIN generate_series(1, 10) AS g
                    """
                )
            )
            for tbl in TABLES:
                conn.execute(text(f'ANALYZE "{tbl}"'))

            conn.execute(text(f'CREATE ROLE "{rls_role}" NOSUPERUSER NOBYPASSRLS'))
            conn.execute(text(f'GRANT USAGE ON SCHEMA public TO "{rls_role}"'))
            for tbl in TABLES:
                conn.execute(text(f'GRANT SELECT ON "{tbl}" TO "{rls_role}"'))

        def _explain(sql: str, params: dict[str, object], *, rls: bool = False) -> str:
            with engine.begin() as conn:
                if rls:
                    conn.execute(text(f'SET LOCAL ROLE "{rls_role}"'))
                    conn.execute(
                        text(
                            "SELECT set_config('app.current_workspace_id', :ws, true)"
                        ),
                        {"ws": str(ws_id)},
                    )
                rows = conn.execute(
                    text(f"EXPLAIN (ANALYZE, BUFFERS) {sql}"), params
                ).all()
            return "\n".join(str(r[0]) for r in rows)

        # 1a. agent_session_history (session_id, surrogate_id) tail scan
        with engine.connect() as conn:
            tail_cutoff = int(
                conn.execute(
                    text(
                        """
                        SELECT surrogate_id
                        FROM agent_session_history
                        WHERE session_id = :s
                        ORDER BY surrogate_id DESC
                        OFFSET 20 LIMIT 1
                        """
                    ),
                    {"s": session_id},
                ).scalar_one()
            )
        plan = _explain(
            """
            SELECT surrogate_id, content
            FROM agent_session_history
            WHERE session_id = :s AND surrogate_id > :after
            ORDER BY surrogate_id ASC
            """,
            {"s": session_id, "after": tail_cutoff},
            rls=True,
        )
        assert "ix_agent_session_history_session_id_surrogate_id" in plan, plan

        # 1b. agent_session_history (session_id, surrogate_id) max(surrogate_id)
        # Pick one of the 50 other sessions in ws_id (typical ~1.8% selectivity).
        with engine.connect() as conn:
            sample_session = conn.execute(
                text(
                    """
                    SELECT session_id
                    FROM agent_session_history
                    WHERE workspace_id = :ws AND session_id <> :s
                    LIMIT 1
                    """
                ),
                {"ws": ws_id, "s": session_id},
            ).scalar_one()
        plan = _explain(
            """
            SELECT max(surrogate_id)
            FROM agent_session_history
            WHERE session_id = :s
            """,
            {"s": sample_session},
            rls=True,
        )
        assert "ix_agent_session_history_session_id_surrogate_id" in plan, plan

        # 2a. agent_session (workspace_id, created_at DESC, id DESC) partial
        plan = _explain(
            """
            SELECT id, title
            FROM agent_session
            WHERE workspace_id = :ws
              AND spawned_by_session_id IS NULL
              AND forked_from_session_id IS NULL
            ORDER BY created_at DESC, id DESC
            LIMIT 25
            """,
            {"ws": ws_id},
            rls=True,
        )
        assert "ix_agent_session_root_workspace_created_at_id" in plan, plan

        # 2b. agent_session (workspace_id, updated_at DESC, id DESC) partial
        plan = _explain(
            """
            SELECT id, title
            FROM agent_session
            WHERE workspace_id = :ws
              AND spawned_by_session_id IS NULL
              AND forked_from_session_id IS NULL
            ORDER BY updated_at DESC, id DESC
            LIMIT 25
            """,
            {"ws": ws_id},
            rls=True,
        )
        assert "ix_agent_session_root_workspace_updated_at_id" in plan, plan

        # 3a. workflow (workspace_id, folder_id, created_at DESC, id DESC)
        plan = _explain(
            """
            SELECT id, title
            FROM workflow
            WHERE workspace_id = :ws AND folder_id = :folder_id
            ORDER BY created_at DESC, id DESC
            LIMIT 25
            """,
            {"ws": ws_id, "folder_id": folder_id},
            rls=True,
        )
        assert "ix_workflow_workspace_folder_created_at_id" in plan, plan

        # 3b. workflow (workspace_id, created_at DESC, id DESC)
        plan = _explain(
            """
            SELECT id, title
            FROM workflow
            WHERE workspace_id = :ws
            ORDER BY created_at DESC, id DESC
            LIMIT 25
            """,
            {"ws": ws_id},
            rls=True,
        )
        assert "ix_workflow_workspace_created_at_id" in plan, plan

        # 4. case_dropdown_option (definition_id, position)
        plan = _explain(
            """
            SELECT id, label, position
            FROM case_dropdown_option
            WHERE definition_id = :defn_id
            ORDER BY position ASC
            """,
            {"defn_id": defn_id},
        )
        assert "ix_case_dropdown_option_definition_id_position" in plan, plan

        # 5a. oauth_account (user_id)
        plan = _explain(
            "SELECT id, oauth_name FROM oauth_account WHERE user_id = :u",
            {"u": user_id},
        )
        assert "ix_oauth_account_user_id" in plan, plan

        # 5b. access_token (user_id)
        plan = _explain(
            "SELECT token, created_at FROM access_token WHERE user_id = :u",
            {"u": user_id},
        )
        assert "ix_access_token_user_id" in plan, plan
    finally:
        with engine.begin() as conn:
            role_exists = conn.execute(
                text("SELECT 1 FROM pg_roles WHERE rolname = :role"),
                {"role": rls_role},
            ).scalar()
            if role_exists:
                for tbl in TABLES:
                    conn.execute(text(f'REVOKE ALL ON "{tbl}" FROM "{rls_role}"'))
                conn.execute(text(f'REVOKE USAGE ON SCHEMA public FROM "{rls_role}"'))
                conn.execute(text(f'DROP ROLE "{rls_role}"'))
        engine.dispose()
