"""Tests for the migration that makes duration event types NOT NULL again."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from typing import Any

import meteorjson as orjson
import pytest
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG
from tracecat.cases.durations.schemas import (
    CaseDurationAnchorSelection,
    CaseDurationChangeAnchor,
    CaseDurationEventAnchor,
)
from tracecat.cases.durations.storage import (
    PLACEHOLDER_TIMESTAMP_PATH,
    StoredAnchor,
    change_anchor_to_storage,
    read_stored_anchors,
)
from tracecat.cases.enums import CaseEventType
from tracecat.db.models import CaseDurationDefinition

MIGRATION_REVISION = "d7a3c91e5b20"
PREVIOUS_REVISION = "c4d8e2a17f30"

_RESOLVED = CaseDurationChangeAnchor(
    field="status",
    to_values=["resolved"],
    selection=CaseDurationAnchorSelection.LAST,
)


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
    """A fresh database at the revision before this migration."""
    admin = create_engine(
        TEST_DB_CONFIG.sys_url_sync, isolation_level="AUTOCOMMIT", poolclass=NullPool
    )
    name = f"test_case_duration_storage_{uuid.uuid4().hex[:8]}"
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        url = TEST_DB_CONFIG.test_url_sync.replace(TEST_DB_CONFIG.test_db_name, name)
        upgrade = _alembic(url, "upgrade", PREVIOUS_REVISION)
        assert upgrade.returncode == 0, upgrade.stderr
        yield url
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def _insert_change_anchor_with_no_event_type(engine: Engine) -> uuid.UUID:
    """Insert a definition whose start is a change anchor stored before
    placeholders: a document with no placeholder record, and no event type."""
    org, ws, definition_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    params: dict[str, Any] = {
        "org": org,
        "slug": f"o-{org.hex}",
        "ws": ws,
        "id": definition_id,
        "anchor": orjson.dumps(
            {"version": 2, **_RESOLVED.model_dump(mode="json")}
        ).decode(),
    }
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
                ":ws, 'd', NULL, 'created_at', '{}', 'LAST', "
                "'CASE_VIEWED', 'created_at', '{}', 'FIRST', "
                "CAST(:anchor AS jsonb))"
            ),
            params,
        )
    return definition_id


def _stored_definition(engine: Engine, definition_id: uuid.UUID) -> Any:
    with engine.connect() as conn:
        return (
            conn.execute(
                text(
                    "SELECT name, start_event_type, start_timestamp_path, "
                    "start_field_filters, start_selection, start_anchor, "
                    "end_event_type, end_timestamp_path, end_field_filters, "
                    "end_selection, end_anchor "
                    "FROM case_duration_definition WHERE id = :id"
                ),
                {"id": definition_id},
            )
            .mappings()
            .one()
        )


def test_upgrade_stores_placeholders_for_sides_with_no_event_type(
    db_url: str,
) -> None:
    """A side with no event type gets the placeholder columns and record the
    app writes for a built change anchor, so it still reads as one."""
    engine = create_engine(db_url, poolclass=NullPool)
    try:
        definition_id = _insert_change_anchor_with_no_event_type(engine)

        result = _alembic(db_url, "upgrade", MIGRATION_REVISION)

        assert result.returncode == 0, result.stderr
        row = _stored_definition(engine, definition_id)
    finally:
        engine.dispose()
    assert row["start_event_type"] == "CASE_CREATED"
    assert row["start_timestamp_path"] == PLACEHOLDER_TIMESTAMP_PATH
    assert row["start_field_filters"] == {}
    assert row["start_selection"] == "LAST"
    assert row["start_anchor"] == change_anchor_to_storage(_RESOLVED)
    # The end, an event anchor, is untouched.
    assert row["end_event_type"] == "CASE_VIEWED"
    assert row["end_anchor"] is None

    entity = CaseDurationDefinition(
        id=definition_id,
        name=row["name"],
        start_event_type=CaseEventType[row["start_event_type"]],
        start_timestamp_path=row["start_timestamp_path"],
        start_field_filters=row["start_field_filters"],
        start_selection=CaseDurationAnchorSelection[row["start_selection"]],
        start_anchor=row["start_anchor"],
        end_event_type=CaseEventType[row["end_event_type"]],
        end_timestamp_path=row["end_timestamp_path"],
        end_field_filters=row["end_field_filters"],
        end_selection=CaseDurationAnchorSelection[row["end_selection"]],
        end_anchor=row["end_anchor"],
    )
    anchors = read_stored_anchors(entity)
    assert anchors.start == StoredAnchor(_RESOLVED)
    assert isinstance(anchors.end.anchor, CaseDurationEventAnchor)
    assert anchors.end.anchor.event_type is CaseEventType.CASE_VIEWED


def test_downgrade_makes_event_types_nullable_again(db_url: str) -> None:
    upgrade = _alembic(db_url, "upgrade", MIGRATION_REVISION)
    assert upgrade.returncode == 0, upgrade.stderr

    downgrade = _alembic(db_url, "downgrade", PREVIOUS_REVISION)

    assert downgrade.returncode == 0, downgrade.stderr
    engine = create_engine(db_url, poolclass=NullPool)
    try:
        # A side with no event type is storable again, as at the previous
        # revision.
        _insert_change_anchor_with_no_event_type(engine)
    finally:
        engine.dispose()
