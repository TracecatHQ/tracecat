"""Tests for the migration that adds table triggers."""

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
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG
from tracecat.db.models import Base, Organization, Workflow, Workspace

MIGRATION_REVISION = "9ee742b54399"
PREVIOUS_REVISION = "3c8e5a1d7f42"
_POSTGRESQL_ENUM_DIFFS = frozenset({"create_enum", "drop_enum", "change_enum_variants"})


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
    """A fresh database at this revision; every test leaves it there."""
    admin = create_engine(
        TEST_DB_CONFIG.sys_url_sync, isolation_level="AUTOCOMMIT", poolclass=NullPool
    )
    name = f"test_table_trigger_{uuid.uuid4().hex[:8]}"
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        url = TEST_DB_CONFIG.test_url_sync.replace(TEST_DB_CONFIG.test_db_name, name)
        _alembic(url, "upgrade", MIGRATION_REVISION)
        yield url
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


@pytest.fixture
def engine(db_url: str) -> Iterator[Engine]:
    engine = create_engine(db_url, poolclass=NullPool)
    try:
        yield engine
    finally:
        engine.dispose()


def _only_changed_tables(
    _object: object,
    name: str | None,
    type_: str,
    _reflected: bool,
    _compare_to: object,
) -> bool:
    return type_ != "table" or name in {"table_trigger", "event_outbox", "tables"}


def _model_drift(engine: Engine) -> list[Any]:
    with engine.connect() as conn:
        context = MigrationContext.configure(
            conn,
            opts={
                "include_object": _only_changed_tables,
                "compare_type": True,
                "compare_server_default": True,
            },
        )
        return [
            diff
            for diff in compare_metadata(context, Base.metadata)
            if not (isinstance(diff, tuple) and diff[0] in _POSTGRESQL_ENUM_DIFFS)
        ]


def _run(engine: Engine, sql: str, **params: Any) -> list[Any]:
    with engine.begin() as conn:
        result = conn.execute(text(sql), params)
        return list(result.all()) if result.returns_rows else []


def _seed(engine: Engine) -> dict[str, uuid.UUID]:
    """A workspace with a source, an object storage event, a table, a table
    trigger with a binding, and a table event."""
    ids = {name: uuid.uuid4() for name in ("org", "ws", "source", "table", "trigger")}
    workflow_id = uuid.uuid4()
    with Session(engine) as db, db.begin():
        db.add(Organization(id=ids["org"], name="o", slug=f"o-{ids['org'].hex}"))
        db.flush()
        db.add(Workspace(id=ids["ws"], organization_id=ids["org"], name="w"))
        db.flush()
        db.add(
            Workflow(id=workflow_id, workspace_id=ids["ws"], title="wf", description="")
        )
    statements = (
        """INSERT INTO event_source (id, workspace_id, kind, name, config, status,
            subscription_status, endpoint_token)
        VALUES (:source, :ws, 'aws_sns', 's', '{}', 'online', 'pending', :token)""",
        "INSERT INTO tables (id, workspace_id, name) VALUES (:table, :ws, 'alerts')",
        """INSERT INTO "trigger" (id, workspace_id, kind, name, status)
        VALUES (:trigger, :ws, 'table', 't', 'online')""",
        """INSERT INTO table_trigger (trigger_id, workspace_id, table_id, operations)
        VALUES (:trigger, :ws, :table, ARRAY['insert'])""",
        """INSERT INTO trigger_binding (id, workspace_id, trigger_id, target_type,
            workflow_id, status)
        VALUES (gen_random_uuid(), :ws, :trigger, 'workflow', :workflow, 'online')""",
        # As the previous release's ingest writes it: no trigger IDs.
        """INSERT INTO event_outbox (workspace_id, kind, source_id, occurrence_key,
            payload)
        VALUES (:ws, 'object_storage', :source, 'object-event', '{}')""",
        """INSERT INTO event_outbox (workspace_id, kind, source_id, trigger_ids,
            occurrence_key, payload)
        VALUES (:ws, 'table', NULL, ARRAY[CAST(:trigger AS uuid)], 'table-event',
            '{}')""",
    )
    params = {**ids, "workflow": workflow_id, "token": uuid.uuid4().hex}
    with engine.begin() as conn:
        for statement in statements:
            conn.execute(text(statement), params)
    return ids


def _cleanup(engine: Engine, ids: dict[str, uuid.UUID]) -> None:
    _run(engine, "DELETE FROM workspace WHERE id = :ws", ws=ids["ws"])
    _run(engine, "DELETE FROM organization WHERE id = :org", org=ids["org"])


def test_upgrade_matches_the_models_and_keeps_old_writes_working(
    engine: Engine,
) -> None:
    assert _model_drift(engine) == []
    assert _run(
        engine,
        "SELECT relrowsecurity FROM pg_class WHERE relname = 'table_trigger'",
    ) == [(True,)]

    ids = _seed(engine)
    # The previous release's ingest names no trigger IDs: they default empty.
    assert _run(
        engine,
        "SELECT kind, trigger_ids FROM event_outbox WHERE workspace_id = :ws"
        " ORDER BY kind",
        ws=ids["ws"],
    ) == [("object_storage", []), ("table", [ids["trigger"]])]
    _cleanup(engine, ids)


def test_a_table_trigger_cannot_name_another_workspaces_table(
    engine: Engine,
) -> None:
    ids = _seed(engine)
    other_ws, other_table = uuid.uuid4(), uuid.uuid4()
    with Session(engine) as db, db.begin():
        db.add(Workspace(id=other_ws, organization_id=ids["org"], name="other"))
    _run(
        engine,
        "INSERT INTO tables (id, workspace_id, name) VALUES (:t, :ws, 'theirs')",
        t=other_table,
        ws=other_ws,
    )
    trigger_id = uuid.uuid4()
    _run(
        engine,
        """INSERT INTO "trigger" (id, workspace_id, kind, name, status)
        VALUES (:t, :ws, 'table', 'x', 'offline')""",
        t=trigger_id,
        ws=ids["ws"],
    )

    with pytest.raises(IntegrityError) as exc:
        _run(
            engine,
            """INSERT INTO table_trigger (trigger_id, workspace_id, table_id,
                operations)
            VALUES (:t, :ws, :table, ARRAY['insert'])""",
            t=trigger_id,
            ws=ids["ws"],
            table=other_table,
        )
    assert "fk_table_trigger_table_id_workspace_id_tables" in str(exc.value)
    _run(engine, "DELETE FROM workspace WHERE id = :ws", ws=other_ws)
    _cleanup(engine, ids)


def test_deleting_a_table_deletes_its_triggers_and_bindings(engine: Engine) -> None:
    ids = _seed(engine)

    _run(engine, "DELETE FROM tables WHERE id = :table", table=ids["table"])

    assert (
        _run(engine, 'SELECT id FROM "trigger" WHERE id = :t', t=ids["trigger"]) == []
    )
    assert (
        _run(
            engine,
            "SELECT id FROM trigger_binding WHERE trigger_id = :t",
            t=ids["trigger"],
        )
        == []
    )
    _cleanup(engine, ids)


def test_downgrade_removes_table_triggers_and_sourceless_events(
    db_url: str, engine: Engine
) -> None:
    ids = _seed(engine)

    _alembic(db_url, "downgrade", PREVIOUS_REVISION)

    assert _run(engine, "SELECT to_regclass('public.table_trigger') IS NULL") == [
        (True,)
    ]
    assert (
        _run(engine, 'SELECT id FROM "trigger" WHERE id = :t', t=ids["trigger"]) == []
    )
    # The object storage event stays; the table event (no source) is gone.
    assert _run(
        engine,
        "SELECT kind FROM event_outbox WHERE workspace_id = :ws",
        ws=ids["ws"],
    ) == [("object_storage",)]
    assert _run(
        engine,
        "SELECT is_nullable FROM information_schema.columns"
        " WHERE table_name = 'event_outbox' AND column_name = 'source_id'",
    ) == [("NO",)]

    _alembic(db_url, "upgrade", MIGRATION_REVISION)
    assert _model_drift(engine) == []
    _cleanup(engine, ids)
