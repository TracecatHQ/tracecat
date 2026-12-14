"""Migration tests for 2264bbb355b2 (reasoning_effort backfill and bidirectional sync trigger)."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Iterator

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG

_PARENT_REVISION = "c4e7a2d91b05"
_TARGET_REVISION = "2264bbb355b2"


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """Disable MinIO-dependent workflow bucket setup for migration tests."""
    yield


def _alembic_ok(db_url: str, *args: str) -> None:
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


def test_reasoning_effort_backfill_and_bidirectional_trigger() -> None:
    """Backfill maps true->high and false->off; trigger keeps old and new writers in sync."""
    admin = create_engine(
        TEST_DB_CONFIG.sys_url_sync, isolation_level="AUTOCOMMIT", poolclass=NullPool
    )
    db_name = f"test_mig_reasoning_{uuid.uuid4().hex[:8]}"
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{db_name}"'))
    mig_url = TEST_DB_CONFIG.test_url_sync.replace(TEST_DB_CONFIG.test_db_name, db_name)
    mig_engine = create_engine(mig_url, poolclass=NullPool)
    try:
        _alembic_ok(mig_url, "upgrade", _PARENT_REVISION)

        org_id = uuid.uuid4()
        ws_id = uuid.uuid4()
        p_true = uuid.uuid4()
        p_false = uuid.uuid4()
        v_true = uuid.uuid4()
        v_false = uuid.uuid4()

        with mig_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO organization (id, name, slug, is_active) "
                    "VALUES (:id, 'Org', :slug, true)"
                ),
                {"id": org_id, "slug": f"org-{org_id.hex[:8]}"},
            )
            conn.execute(
                text(
                    "INSERT INTO workspace (id, name, organization_id) "
                    "VALUES (:id, 'ws', :org_id)"
                ),
                {"id": ws_id, "org_id": org_id},
            )
            for pid, slug, thinking in (
                (p_true, "p-true", True),
                (p_false, "p-false", False),
            ):
                conn.execute(
                    text(
                        "INSERT INTO agent_preset "
                        "(id, workspace_id, name, slug, model_name, model_provider, retries, enable_thinking) "
                        "VALUES (:id, :ws, :slug, :slug, 'm', 'openai', 3, :thinking)"
                    ),
                    {"id": pid, "ws": ws_id, "slug": slug, "thinking": thinking},
                )
            for vid, pid, thinking in (
                (v_true, p_true, True),
                (v_false, p_false, False),
            ):
                conn.execute(
                    text(
                        "INSERT INTO agent_preset_version "
                        "(id, workspace_id, preset_id, version, model_name, model_provider, retries, enable_thinking) "
                        "VALUES (:id, :ws, :pid, 1, 'm', 'openai', 3, :thinking)"
                    ),
                    {"id": vid, "ws": ws_id, "pid": pid, "thinking": thinking},
                )

        _alembic_ok(mig_url, "upgrade", _TARGET_REVISION)

        with mig_engine.begin() as conn:
            # 1. Backfill agrees on both tables.
            assert conn.execute(
                text(
                    "SELECT enable_thinking, reasoning_effort FROM agent_preset WHERE id = :id"
                ),
                {"id": p_true},
            ).one() == (True, "high")
            assert conn.execute(
                text(
                    "SELECT enable_thinking, reasoning_effort FROM agent_preset WHERE id = :id"
                ),
                {"id": p_false},
            ).one() == (False, "off")
            assert conn.execute(
                text(
                    "SELECT enable_thinking, reasoning_effort FROM agent_preset_version WHERE id = :id"
                ),
                {"id": v_true},
            ).one() == (True, "high")
            assert conn.execute(
                text(
                    "SELECT enable_thinking, reasoning_effort FROM agent_preset_version WHERE id = :id"
                ),
                {"id": v_false},
            ).one() == (False, "off")

            # 2. Old-pod INSERTs (omitting reasoning_effort) match backfill on both tables.
            old_p_true = uuid.uuid4()
            old_p_false = uuid.uuid4()
            old_v_true = uuid.uuid4()
            old_v_false = uuid.uuid4()
            for pid, slug, thinking in (
                (old_p_true, "old-true", True),
                (old_p_false, "old-false", False),
            ):
                conn.execute(
                    text(
                        "INSERT INTO agent_preset "
                        "(id, workspace_id, name, slug, model_name, model_provider, retries, enable_thinking) "
                        "VALUES (:id, :ws, :slug, :slug, 'm', 'openai', 3, :thinking)"
                    ),
                    {"id": pid, "ws": ws_id, "slug": slug, "thinking": thinking},
                )
            for vid, pid, thinking in (
                (old_v_true, old_p_true, True),
                (old_v_false, old_p_false, False),
            ):
                conn.execute(
                    text(
                        "INSERT INTO agent_preset_version "
                        "(id, workspace_id, preset_id, version, model_name, model_provider, retries, enable_thinking) "
                        "VALUES (:id, :ws, :pid, 1, 'm', 'openai', 3, :thinking)"
                    ),
                    {"id": vid, "ws": ws_id, "pid": pid, "thinking": thinking},
                )
            assert conn.execute(
                text(
                    "SELECT enable_thinking, reasoning_effort FROM agent_preset WHERE id = :id"
                ),
                {"id": old_p_true},
            ).one() == (True, "high")
            assert conn.execute(
                text(
                    "SELECT enable_thinking, reasoning_effort FROM agent_preset WHERE id = :id"
                ),
                {"id": old_p_false},
            ).one() == (False, "off")
            assert conn.execute(
                text(
                    "SELECT enable_thinking, reasoning_effort FROM agent_preset_version WHERE id = :id"
                ),
                {"id": old_v_true},
            ).one() == (True, "high")
            assert conn.execute(
                text(
                    "SELECT enable_thinking, reasoning_effort FROM agent_preset_version WHERE id = :id"
                ),
                {"id": old_v_false},
            ).one() == (False, "off")

            # 3. New-pod INSERTs (explicit reasoning_effort, default enable_thinking) sync enable_thinking.
            new_default = uuid.uuid4()
            new_off = uuid.uuid4()
            new_low = uuid.uuid4()
            for pid, slug, effort in (
                (new_default, "new-default", None),
                (new_off, "new-off", "off"),
                (new_low, "new-low", "low"),
            ):
                conn.execute(
                    text(
                        "INSERT INTO agent_preset "
                        "(id, workspace_id, name, slug, model_name, model_provider, retries, reasoning_effort) "
                        "VALUES (:id, :ws, :slug, :slug, 'm', 'openai', 3, :effort)"
                    ),
                    {"id": pid, "ws": ws_id, "slug": slug, "effort": effort},
                )
            assert conn.execute(
                text(
                    "SELECT enable_thinking, reasoning_effort FROM agent_preset WHERE id = :id"
                ),
                {"id": new_default},
            ).one() == (True, None)
            assert conn.execute(
                text(
                    "SELECT enable_thinking, reasoning_effort FROM agent_preset WHERE id = :id"
                ),
                {"id": new_off},
            ).one() == (False, "off")
            assert conn.execute(
                text(
                    "SELECT enable_thinking, reasoning_effort FROM agent_preset WHERE id = :id"
                ),
                {"id": new_low},
            ).one() == (True, "low")

            # 4. Bidirectional UPDATEs: new-pod updates reasoning_effort; old-pod updates enable_thinking.
            conn.execute(
                text("UPDATE agent_preset SET reasoning_effort = 'off' WHERE id = :id"),
                {"id": new_low},
            )
            assert conn.execute(
                text(
                    "SELECT enable_thinking, reasoning_effort FROM agent_preset WHERE id = :id"
                ),
                {"id": new_low},
            ).one() == (False, "off")

            conn.execute(
                text("UPDATE agent_preset SET reasoning_effort = NULL WHERE id = :id"),
                {"id": new_low},
            )
            assert conn.execute(
                text(
                    "SELECT enable_thinking, reasoning_effort FROM agent_preset WHERE id = :id"
                ),
                {"id": new_low},
            ).one() == (True, None)

            conn.execute(
                text("UPDATE agent_preset SET enable_thinking = false WHERE id = :id"),
                {"id": new_low},
            )
            assert conn.execute(
                text(
                    "SELECT enable_thinking, reasoning_effort FROM agent_preset WHERE id = :id"
                ),
                {"id": new_low},
            ).one() == (False, "off")

            conn.execute(
                text("UPDATE agent_preset SET enable_thinking = true WHERE id = :id"),
                {"id": new_low},
            )
            assert conn.execute(
                text(
                    "SELECT enable_thinking, reasoning_effort FROM agent_preset WHERE id = :id"
                ),
                {"id": new_low},
            ).one() == (True, "high")

            # 5. agent_catalog model-match columns are present after upgrade.
            match_columns = set(
                conn.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = 'public' "
                        "AND table_name = 'agent_catalog' "
                        "AND column_name IN ('matched_base_model', 'matched_base_model_source')"
                    )
                )
                .scalars()
                .all()
            )
            assert match_columns == {
                "matched_base_model",
                "matched_base_model_source",
            }

        # 6. Downgrade removes reasoning_effort, triggers, function, and catalog match columns.
        _alembic_ok(mig_url, "downgrade", _PARENT_REVISION)
        with mig_engine.begin() as conn:
            remaining = conn.execute(
                text(
                    "SELECT count(*) FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND ("
                    "  (table_name IN ('agent_preset', 'agent_preset_version') AND column_name = 'reasoning_effort')"
                    "  OR (table_name = 'agent_catalog' AND column_name IN ('matched_base_model', 'matched_base_model_source'))"
                    ")"
                )
            ).scalar_one()
            assert remaining == 0
    finally:
        mig_engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)'))
        admin.dispose()
