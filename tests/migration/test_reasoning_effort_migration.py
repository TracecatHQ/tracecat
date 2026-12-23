"""Migration tests for 2264bbb355b2 (reasoning_effort backfill and bidirectional sync trigger)."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Iterator

import pytest
from sqlalchemy import Connection, create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG

_PARENT_REVISION = "a7c3e91f4b2d"
_TARGET_REVISION = "2264bbb355b2"
_GPT_KEY = "openai|openai/gpt-5.4|gpt-5.4"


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


def _insert_preset(
    conn: Connection, ws_id: uuid.UUID, column: str, value: object
) -> tuple[uuid.UUID, uuid.UUID]:
    """Insert a preset and its first version, setting only ``column``."""
    preset_id, version_id = uuid.uuid4(), uuid.uuid4()
    conn.execute(
        text(
            "INSERT INTO agent_preset "
            f"(id, workspace_id, name, slug, model_name, model_provider, retries, {column}) "
            "VALUES (:id, :ws, :slug, :slug, 'm', 'openai', 3, :value)"
        ),
        {
            "id": preset_id,
            "ws": ws_id,
            "slug": f"p-{preset_id.hex[:8]}",
            "value": value,
        },
    )
    conn.execute(
        text(
            "INSERT INTO agent_preset_version "
            f"(id, workspace_id, preset_id, version, model_name, model_provider, retries, {column}) "
            "VALUES (:id, :ws, :pid, 1, 'm', 'openai', 3, :value)"
        ),
        {"id": version_id, "ws": ws_id, "pid": preset_id, "value": value},
    )
    return preset_id, version_id


def _state(
    conn: Connection, ids: tuple[uuid.UUID, uuid.UUID]
) -> set[tuple[bool, str | None]]:
    """The (enable_thinking, reasoning_effort) pairs of a preset and its version."""
    return {
        tuple(
            conn.execute(
                text(
                    f"SELECT enable_thinking, reasoning_effort FROM {table} WHERE id = :id"
                ),
                {"id": row_id},
            ).one()
        )
        for table, row_id in zip(("agent_preset", "agent_preset_version"), ids, strict=True)
    }  # fmt: skip


def _insert_catalog(
    conn: Connection,
    org_id: uuid.UUID | None,
    matched_id: str | None,
    source: str | None,
) -> None:
    conn.execute(
        text(
            "INSERT INTO agent_catalog "
            "(id, organization_id, model_provider, model_name, matched_model_id, match_source) "
            "VALUES (:id, :org_id, 'vllm', :name, :matched_id, :source)"
        ),
        {"id": uuid.uuid4(), "org_id": org_id, "name": uuid.uuid4().hex, "matched_id": matched_id, "source": source},
    )  # fmt: skip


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
        org_id, ws_id = uuid.uuid4(), uuid.uuid4()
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
            backfilled_on = _insert_preset(conn, ws_id, "enable_thinking", True)
            backfilled_off = _insert_preset(conn, ws_id, "enable_thinking", False)

        _alembic_ok(mig_url, "upgrade", _TARGET_REVISION)

        with mig_engine.begin() as conn:
            assert _state(conn, backfilled_on) == {(True, "high")}
            assert _state(conn, backfilled_off) == {(False, "off")}

            # Old-pod inserts omit reasoning_effort and match the backfill.
            old_on = _insert_preset(conn, ws_id, "enable_thinking", True)
            old_off = _insert_preset(conn, ws_id, "enable_thinking", False)
            assert _state(conn, old_on) == {(True, "high")}
            assert _state(conn, old_off) == {(False, "off")}

            # New-pod inserts omit enable_thinking; it follows the level.
            for effort, expected in ((None, (True, None)), ("off", (False, "off"))):
                ids = _insert_preset(conn, ws_id, "reasoning_effort", effort)
                assert _state(conn, ids) == {expected}
            new_low = _insert_preset(conn, ws_id, "reasoning_effort", "low")
            assert _state(conn, new_low) == {(True, "low")}

            for sql, expected in (
                ("SET reasoning_effort = 'off'", (False, "off")),
                ("SET reasoning_effort = NULL", (True, None)),
                ("SET enable_thinking = false", (False, "off")),
                ("SET enable_thinking = true", (True, "high")),
            ):
                conn.execute(
                    text(f"UPDATE agent_preset {sql} WHERE id = :id"),
                    {"id": new_low[0]},
                )
                [row] = conn.execute(
                    text(
                        "SELECT enable_thinking, reasoning_effort FROM agent_preset "
                        "WHERE id = :id"
                    ),
                    {"id": new_low[0]},
                ).all()
                assert tuple(row) == expected

            # Platform rows and the four org match states insert cleanly.
            for valid in (
                (None, None, None),
                (org_id, None, None),
                (org_id, None, "user"),
                (org_id, _GPT_KEY, "auto"),
                (org_id, _GPT_KEY, "user"),
            ):
                _insert_catalog(conn, *valid)
            for invalid in (
                (None, _GPT_KEY, "auto"),
                (None, None, "user"),
                (org_id, None, "auto"),
                (org_id, _GPT_KEY, None),
                (org_id, "   ", "user"),
            ):
                with pytest.raises(IntegrityError), conn.begin_nested():
                    _insert_catalog(conn, *invalid)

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
            # Old pods insert without reasoning_effort once the trigger is gone.
            _insert_preset(conn, ws_id, "enable_thinking", True)
    finally:
        mig_engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)'))
        admin.dispose()
