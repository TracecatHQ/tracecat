"""Verify typed tasks written after the removal migration are still converted."""

import os
import subprocess
import sys
from collections.abc import Iterator
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG
from tracecat.identifiers.workflow import WorkspaceUUID


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    yield


@pytest.fixture
def db_url() -> Iterator[str]:
    admin = create_engine(
        TEST_DB_CONFIG.sys_url_sync, isolation_level="AUTOCOMMIT", poolclass=NullPool
    )
    name = f"test_late_typed_tasks_{uuid4().hex[:8]}"
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        yield TEST_DB_CONFIG.test_url_sync.replace(TEST_DB_CONFIG.test_db_name, name)
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        admin.dispose()


def _migrate(db_url: str, command: str, revision: str) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", command, revision],
        env={**os.environ, "TRACECAT__DB_URI": db_url},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_drop_converts_late_typed_tasks(db_url: str) -> None:
    _migrate(db_url, "upgrade", "4f9d2c6a8b10")
    workspace_id = uuid4()
    schema = f"custom_fields_{WorkspaceUUID.new(workspace_id).short()}"
    params = {
        "workspace": workspace_id,
        "type_id": uuid4(),
        "version": uuid4(),
        "pinned": uuid4(),
        "unpinned": uuid4(),
        "pinned_task": uuid4(),
        "unpinned_task": uuid4(),
        "edited_task": uuid4(),
        "ordinary_task": uuid4(),
        "title": "Review ${{ case.fields.host }}",
        "description": "Investigate ${{ case.fields.host }}",
    }
    engine = create_engine(db_url, poolclass=NullPool)
    try:
        with engine.begin() as conn:
            conn.execute(
                text("""
                    INSERT INTO workspace (id, name, organization_id)
                    SELECT :workspace, 'Late typed tasks', id FROM organization LIMIT 1
                """),
                params,
            )
            conn.execute(
                text("""
                    INSERT INTO case_type (id, workspace_id, ref, name, latest_version)
                    VALUES (:type_id, :workspace, 'legacy', 'Legacy', 1)
                """),
                params,
            )
            conn.execute(
                text("""
                    INSERT INTO case_type_version
                        (id, workspace_id, case_type_id, version, definition)
                    VALUES (:version, :workspace, :type_id, 1, jsonb_build_object(
                        'fields', jsonb_build_array('host'),
                        'tasks', jsonb_build_array(jsonb_build_object(
                            'title', CAST(:title AS text),
                            'description', CAST(:description AS text)
                        ))
                    ))
                """),
                params,
            )
            conn.execute(
                text("""
                    INSERT INTO "case" (id, workspace_id, case_number, summary,
                        description, priority, severity, status, case_type_version_id)
                    VALUES
                        (:pinned, :workspace, 1, 'Pinned', '', 'HIGH', 'LOW', 'NEW', :version),
                        (:unpinned, :workspace, 2, 'Unpinned', '', 'HIGH', 'LOW', 'NEW', NULL)
                """),
                params,
            )
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            conn.execute(
                text(f'CREATE TABLE "{schema}".case_fields (case_id uuid, host text)')
            )
            conn.execute(
                text(f"""
                    INSERT INTO "{schema}".case_fields (case_id, host)
                    VALUES (:pinned, 'pinned host'), (:unpinned, 'unpinned host')
                """),
                params,
            )
            conn.execute(
                text("""
                    INSERT INTO case_task (id, workspace_id, case_id, title,
                        description, priority, status, position, default_trigger_values)
                    VALUES
                        (:pinned_task, :workspace, :pinned, :title, :description,
                            'HIGH', 'IN_PROGRESS', 0, '{"source":"typed"}'),
                        (:unpinned_task, :workspace, :unpinned, :title, :description,
                            'HIGH', 'IN_PROGRESS', 0, '{"source":"typed"}'),
                        (:edited_task, :workspace, :pinned, 'My edited title', :description,
                            'HIGH', 'IN_PROGRESS', 0, '{"source":"typed"}'),
                        (:ordinary_task, :workspace, :pinned, :title, :description,
                            'HIGH', 'IN_PROGRESS', NULL, '{"source":"plain"}')
                """),
                params,
            )

        _migrate(db_url, "upgrade", "629ab41fe370")
        with engine.connect() as conn:
            rows = {
                row[0]: row[1:]
                for row in conn.execute(
                    text("""
                        SELECT id, title, description, status, default_trigger_values
                        FROM case_task WHERE workspace_id = :workspace
                    """),
                    params,
                )
            }
            assert rows[params["pinned_task"]] == (
                "Review pinned host",
                "Investigate pinned host",
                "IN_PROGRESS",
                {"source": "typed"},
            )
            assert rows[params["unpinned_task"]] == (
                "Review unpinned host",
                "Investigate unpinned host",
                "IN_PROGRESS",
                {"source": "typed"},
            )
            assert rows[params["edited_task"]] == (
                "My edited title",
                "Investigate pinned host",
                "IN_PROGRESS",
                {"source": "typed"},
            )
            assert rows[params["ordinary_task"]] == (
                params["title"],
                params["description"],
                "IN_PROGRESS",
                {"source": "plain"},
            )
            inspector = inspect(conn)
            assert not inspector.has_table("case_type")
            assert "position" not in {
                column["name"] for column in inspector.get_columns("case_task")
            }
    finally:
        engine.dispose()
