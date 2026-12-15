"""Migration tests for 2264bbb355b2 (reasoning_effort backfill and bidirectional sync trigger)."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Iterator

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG

_PARENT_REVISION = "a7c3e91f4b2d"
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

            def _state(table: str, row_id: uuid.UUID) -> tuple[bool, str | None]:
                row = conn.execute(
                    text(
                        f"SELECT enable_thinking, reasoning_effort FROM {table} WHERE id = :id"
                    ),
                    {"id": row_id},
                ).one()
                return (row[0], row[1])

            # 1. Backfill agrees on both tables.
            assert _state("agent_preset", p_true) == (True, "high")
            assert _state("agent_preset", p_false) == (False, "off")
            assert _state("agent_preset_version", v_true) == (True, "high")
            assert _state("agent_preset_version", v_false) == (False, "off")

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
            assert _state("agent_preset", old_p_true) == (True, "high")
            assert _state("agent_preset", old_p_false) == (False, "off")
            assert _state("agent_preset_version", old_v_true) == (True, "high")
            assert _state("agent_preset_version", old_v_false) == (False, "off")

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
            assert _state("agent_preset", new_default) == (True, None)
            assert _state("agent_preset", new_off) == (False, "off")
            assert _state("agent_preset", new_low) == (True, "low")

            # 4. Bidirectional UPDATEs: new-pod updates reasoning_effort; old-pod updates enable_thinking.
            for sql, expected in (
                (
                    "UPDATE agent_preset SET reasoning_effort = 'off' WHERE id = :id",
                    (False, "off"),
                ),
                (
                    "UPDATE agent_preset SET reasoning_effort = NULL WHERE id = :id",
                    (True, None),
                ),
                (
                    "UPDATE agent_preset SET enable_thinking = false WHERE id = :id",
                    (False, "off"),
                ),
                (
                    "UPDATE agent_preset SET enable_thinking = true WHERE id = :id",
                    (True, "high"),
                ),
            ):
                conn.execute(text(sql), {"id": new_low})
                assert _state("agent_preset", new_low) == expected

            # 5. agent_catalog model-match columns and CHECK constraints are present after upgrade.
            match_columns = set(
                conn.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = 'public' "
                        "AND table_name = 'agent_catalog' "
                        "AND column_name IN ('matched_model_id', 'match_source')"
                    )
                )
                .scalars()
                .all()
            )
            assert match_columns == {
                "matched_model_id",
                "match_source",
            }
            check_names = set(
                conn.execute(
                    text(
                        "SELECT constraint_name FROM information_schema.table_constraints "
                        "WHERE table_schema = 'public' "
                        "AND table_name = 'agent_catalog' "
                        "AND constraint_type = 'CHECK' "
                        "AND constraint_name LIKE 'ck_agent_catalog_%'"
                    )
                )
                .scalars()
                .all()
            )
            assert {
                "ck_agent_catalog_match_source_valid",
                "ck_agent_catalog_platform_no_match",
                "ck_agent_catalog_match_state_valid",
            } <= check_names

            # All 4 valid org states + platform row insert cleanly.
            for idx, (row_org, matched_id, source) in enumerate(
                (
                    (None, None, None),
                    (org_id, None, None),
                    (org_id, None, "user"),
                    (org_id, "openai|openai/gpt-5.4|gpt-5.4", "auto"),
                    (
                        org_id,
                        "anthropic|anthropic/claude-opus-4-6|claude-opus-4-6",
                        "user",
                    ),
                )
            ):
                conn.execute(
                    text(
                        "INSERT INTO agent_catalog "
                        "(id, organization_id, model_provider, model_name, matched_model_id, match_source) "
                        "VALUES (:id, :org_id, 'vllm', :name, :matched_id, :source)"
                    ),
                    {
                        "id": uuid.uuid4(),
                        "org_id": row_org,
                        "name": f"valid-{idx}",
                        "matched_id": matched_id,
                        "source": source,
                    },
                )

            # Invalid match states are rejected by CHECK constraints.
            for idx, (row_org, matched_id, source) in enumerate(
                (
                    (None, "openai|openai/gpt-5.4|gpt-5.4", "auto"),
                    (None, None, "user"),
                    (org_id, None, "auto"),
                    (org_id, "openai|openai/gpt-5.4|gpt-5.4", None),
                    (org_id, "   ", "user"),
                    (org_id, "openai|openai/gpt-5.4|gpt-5.4", "manual"),
                )
            ):
                with pytest.raises(IntegrityError):
                    with conn.begin_nested():
                        conn.execute(
                            text(
                                "INSERT INTO agent_catalog "
                                "(id, organization_id, model_provider, model_name, matched_model_id, match_source) "
                                "VALUES (:id, :org_id, 'vllm', :name, :matched_id, :source)"
                            ),
                            {
                                "id": uuid.uuid4(),
                                "org_id": row_org,
                                "name": f"invalid-{idx}",
                                "matched_id": matched_id,
                                "source": source,
                            },
                        )

        # 6. Downgrade removes reasoning_effort, triggers, function, and catalog match columns/checks.
        _alembic_ok(mig_url, "downgrade", _PARENT_REVISION)
        with mig_engine.begin() as conn:
            remaining = conn.execute(
                text(
                    "SELECT count(*) FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND ("
                    "  (table_name IN ('agent_preset', 'agent_preset_version') AND column_name = 'reasoning_effort')"
                    "  OR (table_name = 'agent_catalog' AND column_name IN ('matched_model_id', 'match_source'))"
                    ")"
                )
            ).scalar_one()
            assert remaining == 0
            remaining_checks = conn.execute(
                text(
                    "SELECT count(*) FROM information_schema.table_constraints "
                    "WHERE table_schema = 'public' "
                    "AND table_name = 'agent_catalog' "
                    "AND constraint_name IN ("
                    "  'ck_agent_catalog_match_source_valid',"
                    "  'ck_agent_catalog_platform_no_match',"
                    "  'ck_agent_catalog_match_state_valid'"
                    ")"
                )
            ).scalar_one()
            assert remaining_checks == 0
    finally:
        mig_engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)'))
        admin.dispose()
