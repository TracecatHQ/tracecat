"""Tests for the migration that releases rollout-installed resources."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Iterator

import pytest
from sqlalchemy import Connection, create_engine, text
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG

MIGRATION_REVISION = "5d1f7c0a92be"
PREVIOUS_REVISION = "c4b8e2f19a37"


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


@pytest.fixture
def db_url() -> Iterator[str]:
    """A fresh database migrated to the revision before this one."""
    admin = create_engine(
        TEST_DB_CONFIG.sys_url_sync, isolation_level="AUTOCOMMIT", poolclass=NullPool
    )
    name = f"test_release_rollouts_{uuid.uuid4().hex[:8]}"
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


def _seed_managed_preset(
    conn: Connection, workspace_id: uuid.UUID, *, slug: str, source_id: str
) -> uuid.UUID:
    """Create a preset with one package-bound skill, owned through ``source_id``."""
    preset_id, skill_id = uuid.uuid4(), uuid.uuid4()
    params = {
        "ws": workspace_id,
        "preset": preset_id,
        "skill": skill_id,
        "slug": slug,
        "source": source_id,
    }
    conn.execute(
        text(
            "INSERT INTO agent_preset"
            " (id, workspace_id, name, slug, model_name, model_provider, retries)"
            " VALUES (:preset, :ws, :slug, :slug, 'model', 'provider', 1)"
        ),
        params,
    )
    conn.execute(
        text("INSERT INTO skill (id, workspace_id, name) VALUES (:skill, :ws, :slug)"),
        params,
    )
    conn.execute(
        text(
            "INSERT INTO managed_resource"
            " (id, workspace_id, resource_type, local_id, source_id, source_path,"
            "  deployed_tag, deployed_commit_sha)"
            " VALUES (gen_random_uuid(), :ws, 'agent_preset', :preset, :source,"
            "  'agents/a.yml', '1.0.0', 'abc')"
        ),
        params,
    )
    conn.execute(
        text(
            "INSERT INTO managed_preset_skill_binding"
            " (id, workspace_id, preset_id, skill_id)"
            " VALUES (gen_random_uuid(), :ws, :preset, :skill)"
        ),
        params,
    )
    for provider in ("managed", "content-pack", "github"):
        conn.execute(
            text(
                "INSERT INTO workspace_sync_resource_mapping"
                " (id, workspace_id, provider, resource_type, source_id, source_path,"
                "  local_id)"
                " VALUES (gen_random_uuid(), :ws, :provider, 'agent_preset', :source,"
                "  'agents/a.yml', :preset)"
            ),
            {**params, "provider": provider},
        )
    return preset_id


def test_upgrade_releases_rollout_resources_and_keeps_the_content_pack(
    db_url: str,
) -> None:
    engine = create_engine(db_url, poolclass=NullPool)
    org_id, workspace_id = uuid.uuid4(), uuid.uuid4()
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO organization (id, name, slug, is_active)"
                    " VALUES (:id, 'Test', 'test', true)"
                ),
                {"id": org_id},
            )
            conn.execute(
                text(
                    "INSERT INTO workspace (id, organization_id, name)"
                    " VALUES (:id, :org, 'test')"
                ),
                {"id": workspace_id, "org": org_id},
            )
            rollout_preset = _seed_managed_preset(
                conn, workspace_id, slug="from-rollout", source_id="triage"
            )
            pack_preset = _seed_managed_preset(
                conn, workspace_id, slug="from-pack", source_id="content_pack:triage"
            )
            conn.execute(
                text(
                    "INSERT INTO managed_target (id, workspace_id, pinned_tag)"
                    " VALUES (gen_random_uuid(), :ws, 'v1.0.0')"
                ),
                {"ws": workspace_id},
            )

        _alembic(db_url, "upgrade", MIGRATION_REVISION)
        _alembic(db_url, "downgrade", PREVIOUS_REVISION)
        _alembic(db_url, "upgrade", MIGRATION_REVISION)

        with engine.connect() as conn:

            def ids(sql: str) -> set[object]:
                return set(conn.execute(text(sql)).scalars())

            assert ids("SELECT id FROM agent_preset") == {rollout_preset, pack_preset}
            assert ids("SELECT local_id FROM managed_resource") == {pack_preset}
            assert ids("SELECT preset_id FROM managed_preset_skill_binding") == {
                pack_preset
            }
            assert ids("SELECT provider FROM workspace_sync_resource_mapping") == {
                "content-pack",
                "github",
            }
            # Kept until a later release; the previous app version reads it.
            assert ids("SELECT pinned_tag FROM managed_target") == {"v1.0.0"}
    finally:
        engine.dispose()
