"""Tests for the event_source lifecycle migration (a4c8e2f7d103)."""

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
from sqlalchemy import (
    Engine,
    column,
    create_engine,
    insert,
    select,
    table,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG
from tracecat.db.models import Base, Organization

MIGRATION_REVISION = "a4c8e2f7d103"
PREVIOUS_REVISION = "9d3f6a1b2c57"
_POSTGRESQL_ENUM_DIFFS = frozenset({"create_enum", "drop_enum", "change_enum_variants"})

_PRE_MIGRATION_SOURCE = table(
    "event_source",
    column("id"),
    column("workspace_id"),
    column("kind"),
    column("name"),
    column("config", JSONB),
    column("status"),
    column("subscription_status"),
    column("endpoint_token"),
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
    """A fresh database starting at the parent revision."""
    admin = create_engine(
        TEST_DB_CONFIG.sys_url_sync, isolation_level="AUTOCOMMIT", poolclass=NullPool
    )
    name = f"test_evsrc_lifecycle_{uuid.uuid4().hex[:8]}"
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


@pytest.fixture
def engine(db_url: str) -> Iterator[Engine]:
    engine = create_engine(db_url, poolclass=NullPool)
    try:
        yield engine
    finally:
        engine.dispose()


def _only_event_source(
    _object: object,
    name: str | None,
    type_: str,
    _reflected: bool,
    _compare_to: object,
) -> bool:
    return type_ != "table" or name == "event_source"


def _model_drift(engine: Engine) -> list[Any]:
    with engine.connect() as conn:
        context = MigrationContext.configure(
            conn,
            opts={
                "include_object": _only_event_source,
                "compare_type": True,
                "compare_server_default": True,
            },
        )
        return [
            diff
            for diff in compare_metadata(context, Base.metadata)
            if not (isinstance(diff, tuple) and diff[0] in _POSTGRESQL_ENUM_DIFFS)
        ]


def _columns(engine: Engine) -> set[str]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT column_name FROM information_schema.columns"
                " WHERE table_schema = 'public' AND table_name = 'event_source'"
            )
        )
        return set(rows.scalars())


def _has_index(engine: Engine, index_name: str) -> bool:
    with engine.connect() as conn:
        found = conn.execute(
            text(
                "SELECT 1 FROM pg_indexes"
                " WHERE schemaname = 'public'"
                " AND tablename = 'event_source'"
                " AND indexname = :name"
            ),
            {"name": index_name},
        ).scalar_one_or_none()
        return found is not None


def test_upgrade_backfills_ready_matches_model_and_downgrades(
    db_url: str, engine: Engine
) -> None:
    """Existing BYO sources read as ready after upgrade, model matches schema,
    and downgrade/re-upgrade are lossless for existing rows."""
    org_id, ws_id, source_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    with Session(engine) as db, db.begin():
        db.add(Organization(id=org_id, name="o", slug=f"o-{org_id.hex}"))
        db.flush()
        db.execute(
            text(
                "INSERT INTO workspace (id, organization_id, name)"
                " VALUES (:ws_id, :org_id, 'w')"
            ),
            {"ws_id": ws_id, "org_id": org_id},
        )
        db.flush()
        db.execute(
            insert(_PRE_MIGRATION_SOURCE).values(
                id=source_id,
                workspace_id=ws_id,
                kind="aws_sns",
                name="existing-byo",
                config={
                    "topic_arn": "arn:aws:sns:us-east-1:123456789012:existing-topic"
                },
                status="online",
                subscription_status="confirmed",
                endpoint_token=uuid.uuid4().hex,
            )
        )

    _alembic(db_url, "upgrade", MIGRATION_REVISION)

    assert {"provisioning_status", "provisioning_error", "deleted_at"} <= _columns(
        engine
    )
    assert _has_index(engine, "ix_event_source_provisioning_work")
    assert _model_drift(engine) == []

    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT provisioning_status, provisioning_error, deleted_at"
                " FROM event_source WHERE id = :id"
            ),
            {"id": source_id},
        ).one()
    assert row == ("ready", None, None)

    # Simulate an older app version inserting without the new columns.
    old_app_source_id = uuid.uuid4()
    with Session(engine) as db, db.begin():
        db.execute(
            insert(_PRE_MIGRATION_SOURCE).values(
                id=old_app_source_id,
                workspace_id=ws_id,
                kind="aws_sns",
                name="old-app-write",
                config={"topic_arn": "arn:aws:sns:us-east-1:123456789012:old-app"},
                status="offline",
                subscription_status="pending",
                endpoint_token=uuid.uuid4().hex,
            )
        )
    with engine.connect() as conn:
        old_row = conn.execute(
            text(
                "SELECT provisioning_status, provisioning_error, deleted_at"
                " FROM event_source WHERE id = :id"
            ),
            {"id": old_app_source_id},
        ).one()
    assert old_row == ("ready", None, None)

    # Downgrade removes the new columns and index while preserving rows.
    _alembic(db_url, "downgrade", PREVIOUS_REVISION)
    cols_after_down = _columns(engine)
    assert "provisioning_status" not in cols_after_down
    assert "provisioning_error" not in cols_after_down
    assert "deleted_at" not in cols_after_down
    assert not _has_index(engine, "ix_event_source_provisioning_work")
    with engine.connect() as conn:
        names = set(
            conn.execute(
                select(_PRE_MIGRATION_SOURCE.c.name).where(
                    _PRE_MIGRATION_SOURCE.c.workspace_id == ws_id
                )
            ).scalars()
        )
    assert names == {"existing-byo", "old-app-write"}

    # Re-upgrade succeeds cleanly.
    _alembic(db_url, "upgrade", MIGRATION_REVISION)
    assert _model_drift(engine) == []
    assert _has_index(engine, "ix_event_source_provisioning_work")
