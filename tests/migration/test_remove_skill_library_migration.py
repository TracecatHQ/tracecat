"""Tests for removing the managed skill library."""

from __future__ import annotations

import os
import subprocess
import uuid
from collections.abc import Iterator

import pytest
from sqlalchemy import Engine, create_engine, inspect, text
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG

MIGRATION_REVISION = "7b1e4c9a2d58"
PREVIOUS_REVISION = "3d7f2c1b9e40"


def _run_alembic(db_url: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["TRACECAT__DB_URI"] = db_url
    return subprocess.run(
        ["uv", "run", "alembic", *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _upgrade(db_url: str, revision: str) -> None:
    result = _run_alembic(db_url, "upgrade", revision)
    if result.returncode != 0:
        raise RuntimeError(
            f"Alembic upgrade failed:\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )


@pytest.fixture(scope="function")
def migration_db_url() -> Iterator[str]:
    default_engine = create_engine(
        TEST_DB_CONFIG.sys_url_sync,
        isolation_level="AUTOCOMMIT",
        poolclass=NullPool,
    )
    db_name = f"test_skill_library_{uuid.uuid4().hex[:8]}"
    termination_query = text(
        f"""
        SELECT pg_terminate_backend(pg_stat_activity.pid)
        FROM pg_stat_activity
        WHERE pg_stat_activity.datname = '{db_name}'
          AND pid <> pg_backend_pid();
        """
    )

    try:
        with default_engine.connect() as conn:
            conn.execute(termination_query)
            conn.execute(text(f'CREATE DATABASE "{db_name}"'))

        db_url = TEST_DB_CONFIG.test_url_sync.replace(
            TEST_DB_CONFIG.test_db_name, db_name
        )
        _upgrade(db_url, PREVIOUS_REVISION)
        yield db_url
    finally:
        with default_engine.connect() as conn:
            conn.execute(termination_query)
            conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}"'))
        default_engine.dispose()


def _columns(engine: Engine, table: str) -> set[str]:
    return {column["name"] for column in inspect(engine).get_columns(table)}


def _insert_preset(
    engine: Engine,
    *,
    workspace_id: uuid.UUID,
    slug: str,
    library_skills: str | None,
    version_library_skills: list[str | None],
) -> uuid.UUID:
    preset_id = uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO agent_preset (
                    id, workspace_id, name, slug, model_name, model_provider,
                    retries, actions, library_skills
                )
                VALUES (
                    :id, :workspace_id, :slug, :slug, 'model', 'provider',
                    3, '["core.http_request"]'::jsonb,
                    CAST(:library_skills AS jsonb)
                )
                """
            ),
            {
                "id": preset_id,
                "workspace_id": workspace_id,
                "slug": slug,
                "library_skills": library_skills,
            },
        )
        for number, skills in enumerate(version_library_skills, start=1):
            conn.execute(
                text(
                    """
                    INSERT INTO agent_preset_version (
                        id, workspace_id, preset_id, version, model_name,
                        model_provider, retries, actions, library_skills
                    )
                    VALUES (
                        :id, :workspace_id, :preset_id, :version, 'model',
                        'provider', 3, '["core.http_request"]'::jsonb,
                        CAST(:library_skills AS jsonb)
                    )
                    """
                ),
                {
                    "id": uuid.uuid4(),
                    "workspace_id": workspace_id,
                    "preset_id": preset_id,
                    "version": number,
                    "library_skills": skills,
                },
            )
    return preset_id


def test_migration_detaches_library_skills_and_keeps_agents(
    migration_db_url: str,
) -> None:
    """Upgrade drops installs and attachments; presets and versions survive."""
    org_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    engine = create_engine(migration_db_url, poolclass=NullPool)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO organization (id, name, slug, is_active)
                    VALUES (:id, 'Migration org', :slug, true)
                    """
                ),
                {"id": org_id, "slug": f"migration-{org_id.hex[:8]}"},
            )
            conn.execute(
                text(
                    """
                    INSERT INTO workspace (id, name, organization_id)
                    VALUES (:id, 'Migration workspace', :org_id)
                    """
                ),
                {"id": workspace_id, "org_id": org_id},
            )
            for slug in ("aws-iam", "create-sigma-rule"):
                conn.execute(
                    text(
                        """
                        INSERT INTO skill_library_install
                            (id, library_slug, workspace_id)
                        VALUES (:id, :slug, :workspace_id)
                        """
                    ),
                    {"id": uuid.uuid4(), "slug": slug, "workspace_id": workspace_id},
                )
        attached_id = _insert_preset(
            engine,
            workspace_id=workspace_id,
            slug="attached",
            library_skills='["aws-iam", "create-sigma-rule"]',
            version_library_skills=['["aws-iam"]', None],
        )
        plain_id = _insert_preset(
            engine,
            workspace_id=workspace_id,
            slug="plain",
            library_skills=None,
            version_library_skills=[None],
        )

        _upgrade(migration_db_url, MIGRATION_REVISION)

        assert not inspect(engine).has_table("skill_library_install")
        assert "library_skills" not in _columns(engine, "agent_preset")
        assert "library_skills" not in _columns(engine, "agent_preset_version")
        with engine.connect() as conn:
            presets = conn.execute(
                text("SELECT id, slug, actions FROM agent_preset ORDER BY slug")
            ).all()
            version_counts = dict(
                conn.execute(
                    text(
                        "SELECT preset_id, count(*) FROM agent_preset_version "
                        "GROUP BY preset_id"
                    )
                )
                .tuples()
                .all()
            )
        assert presets == [
            (attached_id, "attached", ["core.http_request"]),
            (plain_id, "plain", ["core.http_request"]),
        ]
        assert version_counts == {attached_id: 2, plain_id: 1}

        downgrade = _run_alembic(migration_db_url, "downgrade", PREVIOUS_REVISION)
        assert downgrade.returncode != 0
        assert "Database downgrade is unsupported" in downgrade.stderr
    finally:
        engine.dispose()
