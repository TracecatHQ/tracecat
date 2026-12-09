"""Tests for the downgrade guard of the case duration change anchor migration."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG

MIGRATION_REVISION = "c4d8e2a17f30"
PREVIOUS_REVISION = "e209ba9dfa6e"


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


@pytest.fixture
def db_url() -> Iterator[str]:
    """A fresh database at this migration."""
    admin = create_engine(
        TEST_DB_CONFIG.sys_url_sync, isolation_level="AUTOCOMMIT", poolclass=NullPool
    )
    name = f"test_case_duration_anchors_{uuid.uuid4().hex[:8]}"
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        url = TEST_DB_CONFIG.test_url_sync.replace(TEST_DB_CONFIG.test_db_name, name)
        upgrade = _alembic(url, "upgrade", MIGRATION_REVISION)
        assert upgrade.returncode == 0, upgrade.stderr
        yield url
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def _insert_definition(db_url: str, start_anchor: str | None) -> None:
    """Insert an event-anchored definition with ``start_anchor`` as raw JSON."""
    engine: Engine = create_engine(db_url, poolclass=NullPool)
    org, ws = uuid.uuid4(), uuid.uuid4()
    params: dict[str, Any] = {
        "org": org,
        "slug": f"o-{org.hex}",
        "ws": ws,
        "id": uuid.uuid4(),
        "anchor": start_anchor,
    }
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO organization (id, name, slug, is_active) "
                    "VALUES (:org, 'o', :slug, true)"
                ),
                params,
            )
            conn.execute(
                text(
                    "INSERT INTO workspace (id, name, organization_id) "
                    "VALUES (:ws, 'w', :org)"
                ),
                params,
            )
            conn.execute(
                text(
                    "INSERT INTO case_duration_definition (id, workspace_id, name, "
                    "start_event_type, start_timestamp_path, start_field_filters, "
                    "start_selection, end_event_type, end_timestamp_path, "
                    "end_field_filters, end_selection, start_anchor) VALUES (:id, "
                    ":ws, 'd', 'CASE_CREATED', 'created_at', '{}', 'FIRST', "
                    "'CASE_CLOSED', 'created_at', '{}', 'FIRST', "
                    "CAST(:anchor AS jsonb))"
                ),
                params,
            )
    finally:
        engine.dispose()


@pytest.mark.parametrize("start_anchor", [None, "null"])
def test_downgrade_runs_when_no_side_holds_a_document(
    db_url: str, start_anchor: str | None
) -> None:
    """SQL NULL and a JSON null both mean no document, so nothing is lost."""
    _insert_definition(db_url, start_anchor)

    result = _alembic(db_url, "downgrade", PREVIOUS_REVISION)

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "start_anchor", ['{"kind": "change", "field": "status"}', "[]", '"x"']
)
def test_downgrade_refuses_while_a_document_exists(
    db_url: str, start_anchor: str
) -> None:
    """Any document but a JSON null would be dropped with its column."""
    _insert_definition(db_url, start_anchor)

    result = _alembic(db_url, "downgrade", PREVIOUS_REVISION)

    assert result.returncode != 0
    assert "NotImplementedError" in result.stderr
