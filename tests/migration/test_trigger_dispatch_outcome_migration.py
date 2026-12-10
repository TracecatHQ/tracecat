"""Tests for the trigger_dispatch_outcome migration (fcd8a5922bee)."""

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
from sqlalchemy import Engine, create_engine, delete, select, text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG
from tracecat.db.models import (
    Base,
    Organization,
    TriggerDispatchOutcome,
    Workspace,
)

MIGRATION_REVISION = "fcd8a5922bee"
PREVIOUS_REVISION = "cf7e138f8f96"
TABLE = "trigger_dispatch_outcome"
_POSTGRESQL_ENUM_DIFFS = frozenset({"create_enum", "drop_enum", "change_enum_variants"})


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """Disable MinIO-dependent workflow bucket setup for migration tests."""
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


@pytest.fixture(scope="module")
def db_url() -> Iterator[str]:
    """A fresh database migrated to this revision."""
    admin = create_engine(
        TEST_DB_CONFIG.sys_url_sync, isolation_level="AUTOCOMMIT", poolclass=NullPool
    )
    name = f"test_dispatch_outcome_{uuid.uuid4().hex[:8]}"
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        url = TEST_DB_CONFIG.test_url_sync.replace(TEST_DB_CONFIG.test_db_name, name)
        _alembic_ok(url, "upgrade", MIGRATION_REVISION)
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


def _only_outcome_table(
    _object: object,
    name: str | None,
    type_: str,
    _reflected: bool,
    _compare_to: object,
) -> bool:
    return type_ != "table" or name == TABLE


def _model_drift(engine: Engine) -> list[Any]:
    with engine.connect() as conn:
        context = MigrationContext.configure(
            conn,
            opts={
                "include_object": _only_outcome_table,
                "compare_type": True,
                "compare_server_default": True,
            },
        )
        return [
            diff
            for diff in compare_metadata(context, Base.metadata)
            if not (isinstance(diff, tuple) and diff[0] in _POSTGRESQL_ENUM_DIFFS)
        ]


def _has_rls(engine: Engine) -> bool:
    with engine.connect() as conn:
        row = conn.scalar(
            text(
                "SELECT c.relname FROM pg_class c JOIN pg_policies p"
                " ON p.tablename = c.relname AND p.policyname = 'rls_policy_' || c.relname"
                " WHERE c.relrowsecurity AND c.relname = :name"
                " AND p.cmd = 'ALL'"
                " AND p.qual LIKE '%workspace_id = %app.current_workspace_id%'"
                " AND p.with_check LIKE '%workspace_id = %app.current_workspace_id%'"
            ),
            {"name": TABLE},
        )
        return row == TABLE


def _workspaces(engine: Engine) -> tuple[uuid.UUID, uuid.UUID]:
    org, ws_a, ws_b = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    with Session(engine) as db, db.begin():
        db.add(Organization(id=org, name="o", slug=f"o-{org.hex}"))
        db.flush()
        db.add_all(
            [
                Workspace(id=ws_a, organization_id=org, name="a"),
                Workspace(id=ws_b, organization_id=org, name="b"),
            ]
        )
    return ws_a, ws_b


def _violated(exc: pytest.ExceptionInfo[IntegrityError]) -> str | None:
    # psycopg's Diagnostic is untyped here; constraint_name is always present.
    diag = getattr(exc.value.orig, "diag", None)
    return getattr(diag, "constraint_name", None)


def _outcome(
    ws: uuid.UUID,
    *,
    outbox_id: int = 1,
    binding_id: uuid.UUID | None = None,
    status: str = "started",
    attempts: int = 1,
) -> TriggerDispatchOutcome:
    return TriggerDispatchOutcome(
        workspace_id=ws,
        outbox_id=outbox_id,
        trigger_id=uuid.uuid4(),
        binding_id=binding_id or uuid.uuid4(),
        occurrence_key=uuid.uuid4().hex,
        kind="object_storage",
        target_type="workflow",
        status=status,
        attempts=attempts,
    )


def test_upgrade_matches_models_and_enables_rls(engine: Engine) -> None:
    assert _model_drift(engine) == []
    assert _has_rls(engine)


def test_rls_isolates_dispatch_outcomes_by_workspace(engine: Engine) -> None:
    ws_a, ws_b = _workspaces(engine)
    binding_a, binding_b = uuid.uuid4(), uuid.uuid4()
    with Session(engine) as db, db.begin():
        db.add_all(
            [
                _outcome(ws_a, outbox_id=101, binding_id=binding_a, status="started"),
                _outcome(ws_b, outbox_id=102, binding_id=binding_b, status="dropped"),
            ]
        )

    role_name = f"rls_outcome_test_{uuid.uuid4().hex[:8]}"
    with engine.begin() as conn:
        conn.execute(text(f'CREATE ROLE "{role_name}" NOLOGIN NOBYPASSRLS'))
        conn.execute(
            text(f'GRANT SELECT, INSERT, UPDATE, DELETE ON "{TABLE}" TO "{role_name}"')
        )
        conn.execute(
            text(
                f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{role_name}"'
            )
        )
    try:
        with engine.begin() as conn:
            conn.execute(text(f'SET LOCAL ROLE "{role_name}"'))
            conn.execute(text("SELECT set_config('app.rls_bypass', 'off', true)"))
            conn.execute(
                text("SELECT set_config('app.current_workspace_id', '', true)")
            )
            assert conn.scalars(text(f'SELECT binding_id FROM "{TABLE}"')).all() == []

            conn.execute(
                text("SELECT set_config('app.current_workspace_id', :ws, true)"),
                {"ws": str(ws_a)},
            )
            assert conn.scalars(text(f'SELECT binding_id FROM "{TABLE}"')).all() == [
                binding_a
            ]

            with pytest.raises(ProgrammingError):
                conn.execute(
                    text(
                        f'INSERT INTO "{TABLE}"'
                        " (workspace_id, outbox_id, trigger_id, binding_id,"
                        "  occurrence_key, kind, target_type, status)"
                        " VALUES (:ws, 999, :tid, :bid, 'k', 'table', 'workflow', 'started')"
                    ),
                    {"ws": ws_b, "tid": uuid.uuid4(), "bid": uuid.uuid4()},
                )
    finally:
        with engine.begin() as conn:
            conn.execute(text(f'REVOKE ALL ON "{TABLE}" FROM "{role_name}"'))
            conn.execute(
                text(f'REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM "{role_name}"')
            )
            conn.execute(text(f'DROP ROLE IF EXISTS "{role_name}"'))


def test_constraints_enforce_status_attempts_uniqueness_and_workspace_cascade(
    engine: Engine,
) -> None:
    ws_a, _ = _workspaces(engine)
    binding_id = uuid.uuid4()
    with Session(engine) as db, db.begin():
        db.add_all(
            [
                _outcome(ws_a, outbox_id=201, binding_id=binding_id, status="started"),
                _outcome(ws_a, outbox_id=202, status="retryable_failed"),
                _outcome(ws_a, outbox_id=203, status="dropped"),
            ]
        )

    # Duplicate (outbox_id, binding_id) is refused.
    with pytest.raises(IntegrityError) as exc, Session(engine) as db, db.begin():
        db.add(_outcome(ws_a, outbox_id=201, binding_id=binding_id, status="dropped"))
        db.flush()
    assert _violated(exc) == "uq_trigger_dispatch_outcome_outbox_id_binding_id"

    # Invalid status is refused.
    with pytest.raises(IntegrityError) as exc, Session(engine) as db, db.begin():
        db.add(_outcome(ws_a, outbox_id=204, status="unknown"))
        db.flush()
    assert _violated(exc) == "ck_trigger_dispatch_outcome_status"

    # Non-positive attempts is refused.
    with pytest.raises(IntegrityError) as exc, Session(engine) as db, db.begin():
        db.add(_outcome(ws_a, outbox_id=205, attempts=0))
        db.flush()
    assert _violated(exc) == "ck_trigger_dispatch_outcome_attempts_positive"

    # Row-level outcome (binding_id IS NULL) requires status='dropped' and is
    # unique per outbox_id.
    with pytest.raises(IntegrityError) as exc, Session(engine) as db, db.begin():
        row = _outcome(ws_a, outbox_id=206, status="started")
        row.binding_id = None
        row.trigger_id = None
        db.add(row)
        db.flush()
    assert _violated(exc) == "ck_trigger_dispatch_outcome_row_level_drop"

    with Session(engine) as db, db.begin():
        row = _outcome(ws_a, outbox_id=206, status="dropped")
        row.binding_id = None
        row.trigger_id = None
        row.target_type = "none"
        db.add(row)

    with pytest.raises(IntegrityError) as exc, Session(engine) as db, db.begin():
        dup = _outcome(ws_a, outbox_id=206, status="dropped")
        dup.binding_id = None
        dup.trigger_id = None
        dup.target_type = "none"
        db.add(dup)
        db.flush()
    assert _violated(exc) == "uq_trigger_dispatch_outcome_outbox_id_row_level"

    # Deleting workspace cascades to outcomes.
    with Session(engine) as db, db.begin():
        db.execute(delete(Workspace).where(Workspace.id == ws_a))
    with Session(engine) as db:
        remaining = db.scalars(
            select(TriggerDispatchOutcome.id).where(
                TriggerDispatchOutcome.workspace_id == ws_a
            )
        ).all()
        assert remaining == []


def test_downgrade_and_reupgrade_roundtrip(db_url: str, engine: Engine) -> None:
    _alembic_ok(db_url, "downgrade", PREVIOUS_REVISION)
    with engine.connect() as conn:
        exists = conn.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM information_schema.tables"
                " WHERE table_schema = 'public' AND table_name = :name)"
            ),
            {"name": TABLE},
        )
        assert not exists

    _alembic_ok(db_url, "upgrade", MIGRATION_REVISION)
    assert _model_drift(engine) == []
    assert _has_rls(engine)

    # Pre-existing table without RLS still receives the policy on upgrade.
    with engine.begin() as conn:
        conn.execute(text(f'DROP POLICY IF EXISTS rls_policy_{TABLE} ON "{TABLE}"'))
        conn.execute(text(f'ALTER TABLE "{TABLE}" DISABLE ROW LEVEL SECURITY'))
    assert not _has_rls(engine)
    _alembic_ok(db_url, "stamp", PREVIOUS_REVISION)
    _alembic_ok(db_url, "upgrade", MIGRATION_REVISION)
    assert _has_rls(engine)
