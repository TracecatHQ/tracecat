"""Migration, grant, isolation, and EXPLAIN tests for case search views (a3b8c5d2e9f4).

Verifies ``public.case_search_source`` and ``public.case_search_vocabulary``
against a real Alembic-migrated PostgreSQL database as non-owner,
``NOBYPASSRLS`` roles with row-level security enforced on ``public."case"``
and ``public.case_search_word``.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Connection, Engine, create_engine, text
from sqlalchemy.exc import DBAPIError, ProgrammingError
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG
from tracecat.db.models import Base
from tracecat.db.roles import RoleNames, owner_statements
from tracecat.db.tenant_rls import RLS_BYPASS_ON, RLS_BYPASS_VAR, RLS_WORKSPACE_ID_VAR

MIGRATION_REVISION = "a3b8c5d2e9f4"
PREVIOUS_REVISION = "d7e2b9a4f1c8"

SOURCE_VIEW = "case_search_source"
VOCAB_VIEW = "case_search_vocabulary"
EXPECTED_SOURCE_COLUMNS = (
    "id",
    "workspace_id",
    "case_number",
    "summary",
    "description",
    "summary_tsv",
    "description_tsv",
    "summary_words",
    "description_words",
    "summary_lexemes",
    "description_lexemes",
    "status",
)
EXPECTED_VOCAB_COLUMNS = ("id", "workspace_id", "word")
_POSTGRESQL_ENUM_DIFFS = frozenset({"create_enum", "drop_enum", "change_enum_variants"})


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """Disable MinIO-dependent workflow bucket setup for migration tests."""
    yield


@pytest.fixture(autouse=True)
def clean_redis_db() -> Iterator[None]:
    """Disable Redis-dependent cleanup for Postgres-only migration tests."""
    yield


def _alembic(db_url: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        env={**os.environ, "TRACECAT__DB_URI": db_url},
        capture_output=True,
        text=True,
        check=False,
    )


def _alembic_ok(db_url: str, *args: str) -> None:
    result = _alembic(db_url, *args)
    assert result.returncode == 0, (
        f"alembic {' '.join(args)} failed:\n{result.stdout}\n{result.stderr}"
    )


def _terminate_and_drop(admin: Engine, db_name: str) -> None:
    with admin.connect() as conn:
        conn.execute(
            text(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = :name AND pid <> pg_backend_pid()"
            ),
            {"name": db_name},
        )
        conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}"'))


@pytest.fixture(scope="module")
def db_url() -> Iterator[str]:
    """A fresh database migrated to this revision."""
    admin = create_engine(
        TEST_DB_CONFIG.sys_url_sync, isolation_level="AUTOCOMMIT", poolclass=NullPool
    )
    name = f"test_case_search_views_{uuid.uuid4().hex[:8]}"
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    url = TEST_DB_CONFIG.test_url_sync.replace(TEST_DB_CONFIG.test_db_name, name)
    try:
        _alembic_ok(url, "upgrade", MIGRATION_REVISION)
        yield url
    finally:
        _terminate_and_drop(admin, name)
        admin.dispose()


@pytest.fixture
def engine(db_url: str) -> Iterator[Engine]:
    eng = create_engine(db_url, poolclass=NullPool)
    try:
        yield eng
    finally:
        eng.dispose()


def _create_workspaces(conn: Connection) -> tuple[uuid.UUID, uuid.UUID]:
    org_a, org_b = uuid.uuid4(), uuid.uuid4()
    ws_a, ws_b = uuid.uuid4(), uuid.uuid4()
    conn.execute(
        text(
            "INSERT INTO organization (id, name, slug, is_active) VALUES "
            "(:org_a, 'org-a', :slug_a, true), (:org_b, 'org-b', :slug_b, true)"
        ),
        {
            "org_a": org_a,
            "org_b": org_b,
            "slug_a": f"org-a-{org_a.hex[:8]}",
            "slug_b": f"org-b-{org_b.hex[:8]}",
        },
    )
    conn.execute(
        text(
            "INSERT INTO workspace (id, organization_id, name) VALUES "
            "(:ws_a, :org_a, 'ws-a'), (:ws_b, :org_b, 'ws-b')"
        ),
        {"ws_a": ws_a, "ws_b": ws_b, "org_a": org_a, "org_b": org_b},
    )
    return ws_a, ws_b


def _insert_case(
    conn: Connection,
    *,
    workspace_id: uuid.UUID,
    case_number: int,
    summary: str,
    description: str,
) -> uuid.UUID:
    case_id = uuid.uuid4()
    conn.execute(
        text(
            'INSERT INTO public."case" '
            "(id, workspace_id, case_number, summary, description, status, priority, severity) "
            "VALUES (:id, :ws, :num, :summary, :description, 'NEW', 'MEDIUM', 'LOW')"
        ),
        {
            "id": case_id,
            "ws": workspace_id,
            "num": case_number,
            "summary": summary,
            "description": description,
        },
    )
    return case_id


def _apply_session_context(
    conn: Connection,
    *,
    bypass: str | None,
    workspace_id: str | None,
) -> None:
    if bypass is None:
        conn.execute(text(f"RESET {RLS_BYPASS_VAR}"))
    else:
        conn.execute(
            text(f"SELECT set_config('{RLS_BYPASS_VAR}', :val, true)"),
            {"val": bypass},
        )
    if workspace_id is None:
        conn.execute(text(f"RESET {RLS_WORKSPACE_ID_VAR}"))
    else:
        conn.execute(
            text(f"SELECT set_config('{RLS_WORKSPACE_ID_VAR}', :val, true)"),
            {"val": workspace_id},
        )


def _walk_plan_nodes(node: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield node
    for child in node.get("Plans", ()):
        yield from _walk_plan_nodes(child)


def test_views_schema_ownership_options_and_policy_alignment(engine: Engine) -> None:
    """Verify columns, ownership, non-FORCE RLS, view options, and autogenerate."""
    with engine.connect() as conn:
        # Both underlying tables must have RLS enabled without FORCE so owner-run
        # view scans skip RLS and keep GIN/trigram index pushdown.
        for table in ("case", "case_search_word"):
            relrowsecurity, relforcerowsecurity, table_owner = conn.execute(
                text(
                    "SELECT c.relrowsecurity, c.relforcerowsecurity, c.relowner "
                    "FROM pg_catalog.pg_class c "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'public' AND c.relname = :table"
                ),
                {"table": table},
            ).one()
            assert relrowsecurity is True
            assert relforcerowsecurity is False
            assert table_owner is not None

        for view_name, table_name, expected_cols in (
            (SOURCE_VIEW, "case", EXPECTED_SOURCE_COLUMNS),
            (VOCAB_VIEW, "case_search_word", EXPECTED_VOCAB_COLUMNS),
        ):
            view_owner, relkind, reloptions, viewdef = conn.execute(
                text(
                    "SELECT c.relowner, c.relkind, c.reloptions, "
                    "pg_catalog.pg_get_viewdef(c.oid, true) "
                    "FROM pg_catalog.pg_class c "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'public' AND c.relname = :view"
                ),
                {"view": view_name},
            ).one()
            table_owner = conn.scalar(
                text(
                    "SELECT c.relowner FROM pg_catalog.pg_class c "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'public' AND c.relname = :table"
                ),
                {"table": table_name},
            )
            assert relkind == "v"
            assert view_owner == table_owner
            # Neither security_barrier nor security_invoker may be set.
            options = set(reloptions or ())
            assert not any(
                opt.startswith(("security_barrier=", "security_invoker="))
                for opt in options
            ), f"Unexpected security options on {view_name}: {options}"

            actual_cols = tuple(
                conn.scalars(
                    text(
                        "SELECT a.attname FROM pg_catalog.pg_attribute a "
                        "JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
                        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE n.nspname = 'public' AND c.relname = :view "
                        "AND a.attnum > 0 AND NOT a.attisdropped "
                        "ORDER BY a.attnum"
                    ),
                    {"view": view_name},
                ).all()
            )
            assert actual_cols == expected_cols

            # Compare live view definition with live RLS policy qual so they
            # cannot silently drift apart.
            policy_qual = conn.scalar(
                text(
                    "SELECT qual FROM pg_catalog.pg_policies "
                    "WHERE schemaname = 'public' AND tablename = :table "
                    "AND policyname = :policy"
                ),
                {"table": table_name, "policy": f"rls_policy_{table_name}"},
            )
            assert policy_qual is not None
            for token in (RLS_BYPASS_VAR, RLS_BYPASS_ON, RLS_WORKSPACE_ID_VAR):
                assert token in policy_qual
                assert token in viewdef
            assert "CROSS JOIN" in viewdef

        # Alembic autogenerate must not see either view as a stray table to drop.
        def _only_views_filter(
            _obj: object,
            name: str | None,
            type_: str,
            _reflected: bool,
            _compare_to: object,
        ) -> bool:
            return type_ == "table" and name in (SOURCE_VIEW, VOCAB_VIEW)

        mc = MigrationContext.configure(
            conn,
            opts={"include_object": _only_views_filter},
        )
        diffs = [
            diff
            for diff in compare_metadata(mc, Base.metadata)
            if not (isinstance(diff, tuple) and diff[0] in _POSTGRESQL_ENUM_DIFFS)
        ]
        assert diffs == []


def test_isolation_parity_and_write_protection_as_non_owner(engine: Engine) -> None:
    """Enforce every tenant-isolation invariant as a non-owner NOBYPASSRLS role."""
    role_name = f"rls_view_app_{uuid.uuid4().hex[:8]}"
    with engine.begin() as conn:
        ws_a, ws_b = _create_workspaces(conn)
        case_a = _insert_case(
            conn,
            workspace_id=ws_a,
            case_number=1,
            summary="Alpha okta alert",
            description="Alpha workspace kerberos event",
        )
        case_b = _insert_case(
            conn,
            workspace_id=ws_b,
            case_number=1,
            summary="Bravo okta alert",
            description="Bravo workspace kerberos event",
        )
        conn.execute(text(f'CREATE ROLE "{role_name}" NOLOGIN NOSUPERUSER NOBYPASSRLS'))
        conn.execute(text(f'GRANT USAGE ON SCHEMA public TO "{role_name}"'))
        conn.execute(
            text(
                f'GRANT SELECT ON public."case", public.case_search_word, '
                f'public.{SOURCE_VIEW}, public.{VOCAB_VIEW} TO "{role_name}"'
            )
        )

    try:
        random_ws = str(uuid.uuid4())
        session_cases: list[tuple[str, str | None, str | None, set[uuid.UUID]]] = [
            ("workspace_a", "off", str(ws_a), {case_a}),
            ("workspace_b", "off", str(ws_b), {case_b}),
            ("unset_both", None, None, set()),
            ("empty_workspace", "off", "", set()),
            ("bypass_unset_ws", "on", None, {case_a, case_b}),
            ("bypass_empty_ws", "on", "", {case_a, case_b}),
            ("bypass_with_ws_a", "on", str(ws_a), {case_a, case_b}),
            ("non_on_bypass_denied", "true", "", set()),
            ("unknown_workspace", "off", random_ws, set()),
        ]

        # 1. View rows equal underlying table rows across every session type,
        #    and missing / wrong workspace filters never leak other workspaces.
        with engine.begin() as conn:
            conn.execute(text(f'SET LOCAL ROLE "{role_name}"'))
            for label, bypass, ws, expected_ids in session_cases:
                _apply_session_context(conn, bypass=bypass, workspace_id=ws)

                view_source_rows = conn.execute(
                    text(
                        f"SELECT {', '.join(EXPECTED_SOURCE_COLUMNS)} "
                        f"FROM public.{SOURCE_VIEW} "
                        "WHERE id IN (:a, :b) ORDER BY id"
                    ),
                    {"a": case_a, "b": case_b},
                ).all()
                table_source_rows = conn.execute(
                    text(
                        f"SELECT {', '.join(EXPECTED_SOURCE_COLUMNS)} "
                        'FROM public."case" '
                        "WHERE id IN (:a, :b) ORDER BY id"
                    ),
                    {"a": case_a, "b": case_b},
                ).all()
                assert view_source_rows == table_source_rows, (
                    f"case_search_source diverged from case in session {label}"
                )
                assert {row[0] for row in view_source_rows} == expected_ids

                view_vocab_rows = conn.execute(
                    text(
                        f"SELECT id, workspace_id, word FROM public.{VOCAB_VIEW} "
                        "WHERE workspace_id IN (:ws_a, :ws_b) ORDER BY id"
                    ),
                    {"ws_a": ws_a, "ws_b": ws_b},
                ).all()
                table_vocab_rows = conn.execute(
                    text(
                        "SELECT id, workspace_id, word FROM public.case_search_word "
                        "WHERE workspace_id IN (:ws_a, :ws_b) ORDER BY id"
                    ),
                    {"ws_a": ws_a, "ws_b": ws_b},
                ).all()
                assert view_vocab_rows == table_vocab_rows, (
                    f"case_search_vocabulary diverged from case_search_word in {label}"
                )
                if expected_ids == set():
                    assert view_vocab_rows == []
                elif expected_ids == {case_a}:
                    assert view_vocab_rows
                    assert {row[1] for row in view_vocab_rows} == {ws_a}
                elif expected_ids == {case_b}:
                    assert view_vocab_rows
                    assert {row[1] for row in view_vocab_rows} == {ws_b}
                else:
                    assert {row[1] for row in view_vocab_rows} == {ws_a, ws_b}

            # Explicit wrong workspace filter and missing filter under ws_a.
            _apply_session_context(conn, bypass="off", workspace_id=str(ws_a))
            assert (
                conn.scalars(
                    text(
                        f"SELECT id FROM public.{SOURCE_VIEW} WHERE workspace_id = :other"
                    ),
                    {"other": ws_b},
                ).all()
                == []
            )
            assert (
                conn.scalars(
                    text(
                        f"SELECT id FROM public.{VOCAB_VIEW} WHERE workspace_id = :other"
                    ),
                    {"other": ws_b},
                ).all()
                == []
            )
            assert conn.scalars(
                text(
                    f"SELECT id FROM public.{SOURCE_VIEW} "
                    "WHERE workspace_id IN (:a, :b)"
                ),
                {"a": ws_a, "b": ws_b},
            ).all() == [case_a]
            # Missing workspace filter completely still returns only ws_a.
            unfiltered_ws_ids = set(
                conn.scalars(
                    text(f"SELECT DISTINCT workspace_id FROM public.{SOURCE_VIEW}")
                ).all()
            )
            assert unfiltered_ws_ids == {ws_a}
            unfiltered_vocab_ws_ids = set(
                conn.scalars(
                    text(f"SELECT DISTINCT workspace_id FROM public.{VOCAB_VIEW}")
                ).all()
            )
            assert unfiltered_vocab_ws_ids == {ws_a}

        # 2. Even when write privileges are explicitly granted on the views,
        #    INSERT, UPDATE, and DELETE must all fail because of the CROSS JOIN.
        with engine.begin() as conn:
            conn.execute(
                text(
                    f"GRANT INSERT, UPDATE, DELETE ON public.{SOURCE_VIEW}, "
                    f'public.{VOCAB_VIEW} TO "{role_name}"'
                )
            )
        with engine.begin() as conn:
            conn.execute(text(f'SET LOCAL ROLE "{role_name}"'))
            for bypass_mode in ("off", "on"):
                _apply_session_context(conn, bypass=bypass_mode, workspace_id=str(ws_a))
                dml_statements = (
                    (
                        f"INSERT INTO public.{SOURCE_VIEW} "
                        "(id, workspace_id, case_number, summary, description, status) "
                        "VALUES (:new_id, :ws_a, 99, 'x', 'y', 'CLOSED')"
                    ),
                    (
                        f"UPDATE public.{SOURCE_VIEW} "
                        "SET workspace_id = :ws_b WHERE id = :case_a"
                    ),
                    (
                        f"UPDATE public.{SOURCE_VIEW} "
                        "SET status = 'CLOSED' WHERE id = :case_a"
                    ),
                    f"DELETE FROM public.{SOURCE_VIEW} WHERE id = :case_a",
                    (
                        f"INSERT INTO public.{VOCAB_VIEW} (workspace_id, word) "
                        "VALUES (:ws_a, 'injected')"
                    ),
                    (
                        f"UPDATE public.{VOCAB_VIEW} "
                        "SET word = 'mutated' WHERE workspace_id = :ws_a"
                    ),
                    f"DELETE FROM public.{VOCAB_VIEW} WHERE workspace_id = :ws_a",
                )
                for stmt in dml_statements:
                    with pytest.raises((ProgrammingError, DBAPIError)):
                        with conn.begin_nested():
                            conn.execute(
                                text(stmt),
                                {
                                    "new_id": uuid.uuid4(),
                                    "ws_a": ws_a,
                                    "ws_b": ws_b,
                                    "case_a": case_a,
                                },
                            )

        # Confirm case_a was not modified, closed, or moved.
        with engine.connect() as conn:
            ws_after, summary_after, status_after = conn.execute(
                text(
                    'SELECT workspace_id, summary, status FROM public."case" WHERE id = :id'
                ),
                {"id": case_a},
            ).one()
            assert ws_after == ws_a
            assert summary_after == "Alpha okta alert"
            assert status_after == "NEW"
    finally:
        with engine.begin() as conn:
            conn.execute(
                text(
                    f'REVOKE ALL ON public."case", public.case_search_word, '
                    f'public.{SOURCE_VIEW}, public.{VOCAB_VIEW} FROM "{role_name}"'
                )
            )
            conn.execute(text(f'REVOKE USAGE ON SCHEMA public FROM "{role_name}"'))
            conn.execute(text(f'DROP ROLE IF EXISTS "{role_name}"'))


def test_odd_inputs_never_leak_other_workspace_text_in_errors(engine: Engine) -> None:
    """Odd search inputs never surface another workspace's text in results or errors."""
    role_name = f"rls_view_odd_{uuid.uuid4().hex[:8]}"
    sentinels = (
        "secretotherwssummary9f3c",
        "secretotherwsdescription8a2d",
        "secretotherwsvocab7k9m",
    )
    with engine.begin() as conn:
        ws_a, ws_b = _create_workspaces(conn)
        _insert_case(
            conn,
            workspace_id=ws_a,
            case_number=1,
            summary="Workspace A normal alert",
            description="Routine workspace A description",
        )
        _insert_case(
            conn,
            workspace_id=ws_b,
            case_number=1,
            summary=f"{sentinels[0]} (special: \\ % _ ' \" [unclosed)",
            description=f"{sentinels[1]} {sentinels[2]} " + ("z" * 400),
        )
        conn.execute(text(f'CREATE ROLE "{role_name}" NOLOGIN NOSUPERUSER NOBYPASSRLS'))
        conn.execute(text(f'GRANT USAGE ON SCHEMA public TO "{role_name}"'))
        conn.execute(
            text(
                f"GRANT SELECT ON public.{SOURCE_VIEW}, public.{VOCAB_VIEW} "
                f'TO "{role_name}"'
            )
        )

    odd_queries: list[tuple[str, dict[str, Any]]] = [
        # Invalid tsquery syntax
        (
            f"SELECT id, summary FROM public.{SOURCE_VIEW} "
            "WHERE summary_tsv @@ to_tsquery('pg_catalog.simple', :q)",
            {"q": "foo & | ! (bar"},
        ),
        # Valid plain/phrase queries with operators, quotes, unicode, huge string
        (
            f"SELECT id, summary, description FROM public.{SOURCE_VIEW} "
            "WHERE summary_tsv @@ plainto_tsquery('pg_catalog.simple', :q) "
            "OR description_tsv @@ phraseto_tsquery('pg_catalog.simple', :q)",
            {"q": f"OR 1=1; -- {sentinels[0]} ' \" \\ % _ \u2603 " + ("a" * 3000)},
        ),
        # Trailing escape character in LIKE (triggers DataError)
        (
            f"SELECT id, summary FROM public.{SOURCE_VIEW} "
            "WHERE lower(summary) LIKE :q ESCAPE '\\'",
            {"q": "trailing\\"},
        ),
        # Wildcard / special character LIKE matching everything
        (
            f"SELECT id, summary, description FROM public.{SOURCE_VIEW} "
            "WHERE lower(summary) LIKE :q OR lower(description) LIKE :q",
            {"q": "%"},
        ),
        # Invalid UUID cast in filter
        (
            f"SELECT id FROM public.{SOURCE_VIEW} WHERE id = CAST(:q AS uuid)",
            {"q": "not-a-uuid"},
        ),
        # Invalid integer cast for case_number
        (
            f"SELECT id FROM public.{SOURCE_VIEW} WHERE case_number = CAST(:q AS int)",
            {"q": "999999999999999999999"},
        ),
        # Invalid regex on summary/description
        (
            f"SELECT id FROM public.{SOURCE_VIEW} WHERE summary ~ :q",
            {"q": "[unclosed"},
        ),
        # Array overlap and trigram operators with odd values on views
        (
            f"SELECT id, summary FROM public.{SOURCE_VIEW} "
            "WHERE summary_words && CAST(:arr AS text[])",
            {"arr": [sentinels[2], "", "'", "\\", "%" * 200]},
        ),
        (
            f"SELECT word FROM public.{VOCAB_VIEW} "
            "WHERE word %>> :q OR strict_word_similarity(:q, word) >= 0.0",
            {"q": sentinels[2]},
        ),
        (
            f"SELECT word FROM public.{VOCAB_VIEW} WHERE word ~ :q",
            {"q": "(?badregex"},
        ),
    ]

    try:
        with engine.begin() as conn:
            conn.execute(text(f'SET LOCAL ROLE "{role_name}"'))
            _apply_session_context(conn, bypass="off", workspace_id=str(ws_a))

            for sql, params in odd_queries:
                try:
                    with conn.begin_nested():
                        rows = conn.execute(text(sql), params).all()
                except DBAPIError as exc:
                    err_text = str(exc)
                    for sentinel in sentinels:
                        assert sentinel not in err_text, (
                            f"Other workspace sentinel leaked in error: {err_text}"
                        )
                else:
                    rendered = repr(rows)
                    for sentinel in sentinels:
                        assert sentinel not in rendered, (
                            f"Other workspace sentinel leaked in result: {rendered}"
                        )
    finally:
        with engine.begin() as conn:
            conn.execute(
                text(
                    f"REVOKE ALL ON public.{SOURCE_VIEW}, public.{VOCAB_VIEW} "
                    f'FROM "{role_name}"'
                )
            )
            conn.execute(text(f'REVOKE USAGE ON SCHEMA public FROM "{role_name}"'))
            conn.execute(text(f'DROP ROLE IF EXISTS "{role_name}"'))


def test_explain_pushes_search_conditions_into_indexes_through_views(
    engine: Engine,
) -> None:
    """Full-text and trigram predicates reach Index Cond / Bitmap Index Scan as app."""
    role_name = f"rls_view_plan_{uuid.uuid4().hex[:8]}"
    rare_case_token = f"rarecasetoken{uuid.uuid4().hex[:8]}"
    # Use a realistic word length (11-12 chars): pg_trgm GIN scan cost scales
    # with the number of trigrams in the query term, so a 22-char synthetic
    # token would cost more in GIN than scanning 2,000 rows.
    rare_vocab_word = "exfiltration"
    rare_vocab_query = "exfiltraton"
    with engine.begin() as conn:
        ws_a, ws_b = _create_workspaces(conn)
        # Seed enough distinct cases and vocabulary words so PostgreSQL prefers
        # the GIN/trigram indexes over sequential scans with default settings.
        conn.execute(
            text(
                'INSERT INTO public."case" '
                "(id, workspace_id, case_number, summary, description, status, priority, severity) "
                "SELECT gen_random_uuid(), :ws, gs, "
                "'Routine alert number ' || gs || ' token' || gs, "
                "'Synthetic incident body with distinctterm' || gs || ' and filler text', "
                "'NEW', 'MEDIUM', 'LOW' "
                "FROM generate_series(1, 600) AS gs"
            ),
            {"ws": ws_a},
        )
        conn.execute(
            text(
                'INSERT INTO public."case" '
                "(id, workspace_id, case_number, summary, description, status, priority, severity) "
                "SELECT gen_random_uuid(), :ws, gs, "
                "'Other workspace alert ' || gs || ' othertok' || gs, "
                "'Other workspace incident body otherdesc' || gs, "
                "'NEW', 'MEDIUM', 'LOW' "
                "FROM generate_series(1, 400) AS gs"
            ),
            {"ws": ws_b},
        )
        _insert_case(
            conn,
            workspace_id=ws_a,
            case_number=601,
            summary=f"Targeted {rare_case_token} investigation",
            description=f"Vocabulary includes {rare_vocab_word} anomaly",
        )
        conn.execute(
            text("SELECT gin_clean_pending_list('public.ix_case_summary_tsv')")
        )
        conn.execute(
            text(
                "SELECT gin_clean_pending_list('public.ix_case_search_word_word_trgm')"
            )
        )
        conn.execute(text('ANALYZE public."case"'))
        conn.execute(text("ANALYZE public.case_search_word"))

        conn.execute(text(f'CREATE ROLE "{role_name}" NOLOGIN NOSUPERUSER NOBYPASSRLS'))
        conn.execute(text(f'GRANT USAGE ON SCHEMA public TO "{role_name}"'))
        conn.execute(
            text(
                f'GRANT SELECT ON public."case", public.case_search_word, '
                f'public.{SOURCE_VIEW}, public.{VOCAB_VIEW} TO "{role_name}"'
            )
        )

    try:
        with engine.begin() as conn:
            conn.execute(text(f'SET LOCAL ROLE "{role_name}"'))
            _apply_session_context(conn, bypass="off", workspace_id=str(ws_a))

            # Control: querying public."case" directly under RLS cannot push @@
            # into an Index Cond (proves RLS is enforced for this role).
            direct_plan = conn.execute(
                text(
                    'EXPLAIN (FORMAT JSON) SELECT id FROM public."case" '
                    "WHERE workspace_id = :ws "
                    "AND summary_tsv @@ plainto_tsquery('pg_catalog.simple', :term)"
                ),
                {"ws": ws_a, "term": rare_case_token},
            ).scalar_one()[0]["Plan"]
            direct_index_conds = [
                str(node.get("Index Cond", ""))
                for node in _walk_plan_nodes(direct_plan)
            ]
            assert not any("@@" in cond for cond in direct_index_conds), (
                f"Control expected RLS to block @@ Index Cond, got: {direct_plan}"
            )

            # View 1: case_search_source pushes @@ into Bitmap Index Scan / Index Cond.
            view_plan = conn.execute(
                text(
                    f"EXPLAIN (FORMAT JSON) SELECT id FROM public.{SOURCE_VIEW} "
                    "WHERE summary_tsv @@ plainto_tsquery('pg_catalog.simple', :term)"
                ),
                {"term": rare_case_token},
            ).scalar_one()[0]["Plan"]
            view_nodes = list(_walk_plan_nodes(view_plan))
            fts_index_nodes = [
                node
                for node in view_nodes
                if node.get("Node Type") in ("Bitmap Index Scan", "Index Scan")
                and node.get("Index Name") == "ix_case_summary_tsv"
                and "@@" in str(node.get("Index Cond", ""))
            ]
            assert fts_index_nodes, (
                f"Expected @@ to reach ix_case_summary_tsv Index Cond via view; "
                f"plan was: {view_plan}"
            )

            # View 2: case_search_vocabulary pushes %>> into trigram Bitmap Index Scan.
            # Disable seqscan locally so the small test vocabulary table exercises
            # index eligibility; even with seqscan off, direct table access under
            # RLS still cannot put %>> in Index Cond (control check).
            conn.execute(text("SET LOCAL enable_seqscan = off"))
            direct_vocab_plan = conn.execute(
                text(
                    "EXPLAIN (FORMAT JSON) SELECT word FROM public.case_search_word "
                    "WHERE workspace_id = :ws AND word %>> :term"
                ),
                {"ws": ws_a, "term": rare_vocab_query},
            ).scalar_one()[0]["Plan"]
            direct_vocab_conds = [
                str(node.get("Index Cond", ""))
                for node in _walk_plan_nodes(direct_vocab_plan)
            ]
            assert not any("%>>" in cond for cond in direct_vocab_conds), (
                f"Control expected RLS to block %>> Index Cond, got: {direct_vocab_plan}"
            )

            vocab_plan = conn.execute(
                text(
                    f"EXPLAIN (FORMAT JSON) SELECT word FROM public.{VOCAB_VIEW} "
                    "WHERE word %>> :term"
                ),
                {"term": rare_vocab_query},
            ).scalar_one()[0]["Plan"]
            vocab_nodes = list(_walk_plan_nodes(vocab_plan))
            trgm_index_nodes = [
                node
                for node in vocab_nodes
                if node.get("Node Type") in ("Bitmap Index Scan", "Index Scan")
                and node.get("Index Name") == "ix_case_search_word_word_trgm"
                and "%>>" in str(node.get("Index Cond", ""))
            ]
            assert trgm_index_nodes, (
                "Expected %>> to reach ix_case_search_word_word_trgm Index Cond "
                f"via view; plan was: {vocab_plan}"
            )
    finally:
        with engine.begin() as conn:
            conn.execute(
                text(
                    f'REVOKE ALL ON public."case", public.case_search_word, '
                    f'public.{SOURCE_VIEW}, public.{VOCAB_VIEW} FROM "{role_name}"'
                )
            )
            conn.execute(text(f'REVOKE USAGE ON SCHEMA public FROM "{role_name}"'))
            conn.execute(text(f'DROP ROLE IF EXISTS "{role_name}"'))


def test_non_superuser_migration_copies_select_grants_strips_default_writes_and_roundtrips() -> (
    None
):
    """Test custom separate login, default-priv write stripping, roles.py, and downgrade.

    Runs the actual migration upgrade as a non-superuser owner role (no
    SUPERUSER, no BYPASSRLS) to verify:
    - Custom separate logins with SELECT on ``case`` / ``case_search_word``
      automatically gain SELECT (and no write privileges) on the views.
    - Default privileges granting SELECT/INSERT/UPDATE/DELETE on TABLES to an
      app role do NOT leave write privileges on the views.
    - ``tracecat.db.roles.owner_statements()`` preserves read-only privileges
      on the views after ``GRANT ... ON ALL TABLES IN SCHEMA public``.
    - Upgrade -> downgrade -> upgrade works cleanly without losing data.
    """
    admin = create_engine(
        TEST_DB_CONFIG.sys_url_sync, isolation_level="AUTOCOMMIT", poolclass=NullPool
    )
    suffix = uuid.uuid4().hex[:8]
    db_name = f"test_csv_grants_{suffix}"
    owner_role = f"csv_owner_{suffix}"
    app_role = f"csv_app_{suffix}"
    custom_login = f"csv_custom_{suffix}"
    no_access_role = f"csv_none_{suffix}"
    readonly_role = f"csv_ro_{suffix}"
    dyn_owner_role = f"csv_dyn_{suffix}"
    migrator_role = f"csv_mig_{suffix}"
    runtime_role = f"csv_rt_{suffix}"

    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{db_name}"'))
    db_url = TEST_DB_CONFIG.test_url_sync.replace(TEST_DB_CONFIG.test_db_name, db_name)
    eng = create_engine(db_url, poolclass=NullPool)
    try:
        # Migrate up to the revision just before ours, then hand schema objects
        # to a non-superuser owner role and configure realistic grants.
        _alembic_ok(db_url, "upgrade", PREVIOUS_REVISION)

        with eng.begin() as conn:
            ws_a, ws_b = _create_workspaces(conn)
            case_a = _insert_case(
                conn,
                workspace_id=ws_a,
                case_number=1,
                summary="Custom login visibility probe",
                description="Workspace A probe text",
            )
            _insert_case(
                conn,
                workspace_id=ws_b,
                case_number=1,
                summary="Other workspace hidden probe",
                description="Workspace B probe text",
            )

            conn.execute(
                text(
                    f"CREATE ROLE \"{owner_role}\" LOGIN PASSWORD 'ownerpass' "
                    "NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE"
                )
            )
            conn.execute(
                text(f'CREATE ROLE "{app_role}" NOLOGIN NOSUPERUSER NOBYPASSRLS')
            )
            conn.execute(
                text(
                    f"CREATE ROLE \"{custom_login}\" LOGIN PASSWORD 'custompass' "
                    "NOSUPERUSER NOBYPASSRLS"
                )
            )
            conn.execute(
                text(f'CREATE ROLE "{no_access_role}" NOLOGIN NOSUPERUSER NOBYPASSRLS')
            )
            conn.execute(
                text(f'CREATE ROLE "{readonly_role}" NOLOGIN NOSUPERUSER NOBYPASSRLS')
            )
            conn.execute(
                text(f'CREATE ROLE "{dyn_owner_role}" NOLOGIN NOSUPERUSER NOBYPASSRLS')
            )
            conn.execute(
                text(f'CREATE ROLE "{migrator_role}" NOLOGIN NOSUPERUSER NOBYPASSRLS')
            )
            conn.execute(
                text(f'CREATE ROLE "{runtime_role}" NOLOGIN NOSUPERUSER NOBYPASSRLS')
            )

            conn.execute(
                text(f'GRANT CONNECT ON DATABASE "{db_name}" TO "{owner_role}"')
            )
            conn.execute(
                text(f'GRANT USAGE, CREATE ON SCHEMA public TO "{owner_role}"')
            )
            conn.execute(
                text(
                    f'GRANT USAGE ON SCHEMA public TO "{app_role}", '
                    f'"{custom_login}", "{no_access_role}", "{readonly_role}"'
                )
            )
            # Hand all public tables and sequences to the non-superuser owner.
            conn.execute(
                text(
                    f"""
                    DO $$
                    DECLARE r record;
                    BEGIN
                        FOR r IN
                            SELECT c.relname, c.relkind
                            FROM pg_catalog.pg_class c
                            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                            WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'S')
                              AND NOT EXISTS (
                                  SELECT 1 FROM pg_catalog.pg_depend d
                                  WHERE d.classid = 'pg_catalog.pg_class'::regclass
                                    AND d.objid = c.oid AND d.deptype = 'e'
                              )
                              AND NOT (
                                  c.relkind = 'S' AND EXISTS (
                                      SELECT 1 FROM pg_catalog.pg_depend d
                                      WHERE d.classid = 'pg_catalog.pg_class'::regclass
                                        AND d.objid = c.oid
                                        AND d.refclassid = 'pg_catalog.pg_class'::regclass
                                        AND d.deptype IN ('a', 'i')
                                  )
                              )
                        LOOP
                            IF r.relkind = 'S' THEN
                                EXECUTE format('ALTER SEQUENCE public.%I OWNER TO %I', r.relname, '{owner_role}');
                            ELSE
                                EXECUTE format('ALTER TABLE public.%I OWNER TO %I', r.relname, '{owner_role}');
                            END IF;
                        END LOOP;
                        FOR r IN
                            SELECT p.oid::pg_catalog.regprocedure AS sig
                            FROM pg_catalog.pg_proc p
                            JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
                            WHERE n.nspname = 'public'
                              AND NOT EXISTS (
                                  SELECT 1 FROM pg_catalog.pg_depend d
                                  WHERE d.classid = 'pg_catalog.pg_proc'::regclass
                                    AND d.objid = p.oid AND d.deptype = 'e'
                              )
                        LOOP
                            EXECUTE format('ALTER ROUTINE %s OWNER TO %I', r.sig, '{owner_role}');
                        END LOOP;
                    END
                    $$;
                    """
                )
            )
            # Default privileges matching tracecat/db/roles.py: app gets DML on
            # every newly created table or view owned by owner_role.
            conn.execute(
                text(
                    f'ALTER DEFAULT PRIVILEGES FOR ROLE "{owner_role}" '
                    f"IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE "
                    f'ON TABLES TO "{app_role}"'
                )
            )
            conn.execute(
                text(
                    f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public "
                    f'TO "{app_role}"'
                )
            )
            # Custom separate login: ONLY SELECT on case and case_search_word,
            # NO default privileges.
            conn.execute(
                text(
                    f'GRANT SELECT ON public."case", public.case_search_word '
                    f'TO "{custom_login}"'
                )
            )

        # Run our migration as the NON-SUPERUSER owner role!
        owner_url = db_url.replace("postgres:postgres@", f"{owner_role}:ownerpass@")
        _alembic_ok(owner_url, "upgrade", MIGRATION_REVISION)

        with eng.begin() as conn:
            for view in (SOURCE_VIEW, VOCAB_VIEW):
                # Default-privilege role keeps SELECT, has NO write privileges.
                assert conn.scalar(
                    text(f"SELECT has_table_privilege(:r, 'public.{view}', 'SELECT')"),
                    {"r": app_role},
                )
                for priv in ("INSERT", "UPDATE", "DELETE", "TRUNCATE"):
                    assert not conn.scalar(
                        text(f"SELECT has_table_privilege(:r, 'public.{view}', :p)"),
                        {"r": app_role, "p": priv},
                    ), f"{app_role} should not retain {priv} on {view}"

                # Custom separate login got SELECT copied and NO write privileges.
                assert conn.scalar(
                    text(f"SELECT has_table_privilege(:r, 'public.{view}', 'SELECT')"),
                    {"r": custom_login},
                )
                for priv in ("INSERT", "UPDATE", "DELETE", "TRUNCATE"):
                    assert not conn.scalar(
                        text(f"SELECT has_table_privilege(:r, 'public.{view}', :p)"),
                        {"r": custom_login, "p": priv},
                    )

                # Unprivileged role did NOT get SELECT.
                assert not conn.scalar(
                    text(f"SELECT has_table_privilege(:r, 'public.{view}', 'SELECT')"),
                    {"r": no_access_role},
                )

            # Custom separate login can actually read only its workspace's rows.
            conn.execute(text(f'SET LOCAL ROLE "{custom_login}"'))
            _apply_session_context(conn, bypass="off", workspace_id=str(ws_a))
            assert conn.scalars(text(f"SELECT id FROM public.{SOURCE_VIEW}")).all() == [
                case_a
            ]
            vocab_ws = set(
                conn.scalars(
                    text(f"SELECT DISTINCT workspace_id FROM public.{VOCAB_VIEW}")
                ).all()
            )
            assert vocab_ws == {ws_a}

        # Verify tracecat.db.roles.owner_statements() does not re-grant writes
        # on the views when running GRANT ... ON ALL TABLES IN SCHEMA public.
        roles = RoleNames(
            owner=owner_role,
            dynamic_owner=dyn_owner_role,
            readonly=readonly_role,
            migrator=migrator_role,
            app=app_role,
            agent_runtime=runtime_role,
        )
        owner_eng = create_engine(owner_url, poolclass=NullPool)
        try:
            with owner_eng.begin() as conn:
                for stmt in owner_statements(roles):
                    conn.execute(text(stmt))
        finally:
            owner_eng.dispose()

        with eng.connect() as conn:
            for view in (SOURCE_VIEW, VOCAB_VIEW):
                assert conn.scalar(
                    text(f"SELECT has_table_privilege(:r, 'public.{view}', 'SELECT')"),
                    {"r": app_role},
                )
                for priv in ("INSERT", "UPDATE", "DELETE", "TRUNCATE"):
                    assert not conn.scalar(
                        text(f"SELECT has_table_privilege(:r, 'public.{view}', :p)"),
                        {"r": app_role, "p": priv},
                    ), f"owner_statements() left {priv} for {app_role} on {view}"

        # Downgrade -> verify both views dropped and table rows intact -> re-upgrade.
        _alembic_ok(owner_url, "downgrade", PREVIOUS_REVISION)
        with eng.connect() as conn:
            for view in (SOURCE_VIEW, VOCAB_VIEW):
                assert conn.scalar(text(f"SELECT to_regclass('public.{view}')")) is None
            assert (
                conn.scalar(
                    text('SELECT count(*) FROM public."case" WHERE id = :id'),
                    {"id": case_a},
                )
                == 1
            )

        _alembic_ok(owner_url, "upgrade", MIGRATION_REVISION)
        with eng.connect() as conn:
            for view in (SOURCE_VIEW, VOCAB_VIEW):
                assert (
                    conn.scalar(text(f"SELECT to_regclass('public.{view}')"))
                    is not None
                )
                assert conn.scalar(
                    text(f"SELECT has_table_privilege(:r, 'public.{view}', 'SELECT')"),
                    {"r": custom_login},
                )
                assert not conn.scalar(
                    text(f"SELECT has_table_privilege(:r, 'public.{view}', 'INSERT')"),
                    {"r": app_role},
                )
    finally:
        eng.dispose()
        _terminate_and_drop(admin, db_name)
        with admin.connect() as conn:
            for r in (
                custom_login,
                no_access_role,
                app_role,
                readonly_role,
                dyn_owner_role,
                migrator_role,
                runtime_role,
                owner_role,
            ):
                conn.execute(text(f'DROP ROLE IF EXISTS "{r}"'))
        admin.dispose()
