"""Tests for the ``agent_session.is_shared`` backfill and the SET NULL creator key."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Iterator

import pytest
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG

MIGRATION_REVISION = "3c8e1f2a9b47"
PREVIOUS_REVISION = "cd0178e4cec9"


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
    name = f"test_session_is_shared_{uuid.uuid4().hex[:8]}"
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


def _seed(engine: Engine) -> tuple[uuid.UUID, dict[str, uuid.UUID]]:
    """A user and one session per backfill case, written as the old app wrote them."""
    org_id, workspace_id, user_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    sessions = {
        "ownerless": (None, "external_channel", None),
        "workflow": (user_id, "workflow", None),
        "workflow_fork": (user_id, "workflow", "workflow"),
        "private": (user_id, "workspace_chat", None),
    }
    ids = {name: uuid.uuid4() for name in sessions}
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO organization (id, name, slug, is_active)"
                " VALUES (:id, 'Org', :slug, true)"
            ),
            {"id": org_id, "slug": f"org-{org_id.hex[:8]}"},
        )
        conn.execute(
            text(
                "INSERT INTO workspace (id, organization_id, name)"
                " VALUES (:id, :org, 'Workspace')"
            ),
            {"id": workspace_id, "org": org_id},
        )
        conn.execute(
            text(
                'INSERT INTO "user" (id, email, hashed_password, is_active,'
                " is_superuser, is_verified, role)"
                " VALUES (:id, :email, 'x', true, false, true, 'BASIC')"
            ),
            {"id": user_id, "email": f"{user_id.hex[:8]}@example.com"},
        )
        for name, (created_by, entity_type, forked_from) in sessions.items():
            conn.execute(
                text(
                    "INSERT INTO agent_session (id, workspace_id, title, entity_type,"
                    " entity_id, created_by, forked_from_session_id)"
                    " VALUES (:id, :ws, :title, :entity_type, :ws, :created_by,"
                    " :forked_from)"
                ),
                {
                    "id": ids[name],
                    "ws": workspace_id,
                    "title": name,
                    "entity_type": entity_type,
                    "created_by": created_by,
                    "forked_from": ids[forked_from] if forked_from else None,
                },
            )
    return user_id, ids


def _shared(engine: Engine) -> dict[str, bool]:
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT title, is_shared FROM agent_session"))
        return dict(rows.tuples().all())


def _on_delete(engine: Engine) -> str:
    with engine.connect() as conn:
        return conn.execute(
            text(
                "SELECT confdeltype FROM pg_constraint"
                " WHERE conname = 'fk_agent_session_created_by_user' AND convalidated"
            )
        ).scalar_one()


def test_backfill_shares_what_creation_would_and_keeps_sessions_on_user_delete(
    db_url: str,
) -> None:
    engine = create_engine(db_url, poolclass=NullPool)
    try:
        user_id, ids = _seed(engine)
        _alembic(db_url, "upgrade", MIGRATION_REVISION)
        # A user's fork, like a user's own chat, stays theirs.
        assert _shared(engine) == {
            "ownerless": True,
            "workflow": True,
            "workflow_fork": False,
            "private": False,
        }
        assert _on_delete(engine) == "n"

        # A retry after a downgrade lands in the same state.
        _alembic(db_url, "downgrade", PREVIOUS_REVISION)
        assert _on_delete(engine) == "c"
        _alembic(db_url, "upgrade", MIGRATION_REVISION)
        assert _on_delete(engine) == "n"

        with engine.begin() as conn:
            conn.execute(text('DELETE FROM "user" WHERE id = :id'), {"id": user_id})
        with engine.connect() as conn:
            kept = conn.execute(
                text("SELECT id FROM agent_session WHERE created_by IS NULL")
            ).scalars()
            assert set(kept) == set(ids.values())
        assert _shared(engine)["private"] is False
    finally:
        engine.dispose()
