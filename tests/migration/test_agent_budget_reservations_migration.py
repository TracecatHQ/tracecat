"""Tests for the agent budget reservations migration (7914c14867ea)."""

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
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG
from tracecat.db.models import Base

MIGRATION_REVISION = "7914c14867ea"
PREVIOUS_REVISION = "d7f3b8c2a194"
TABLES = ("agent_budget", "agent_budget_balance", "agent_budget_reservation")
_POSTGRESQL_ENUM_DIFFS = frozenset({"create_enum", "drop_enum", "change_enum_variants"})
FUNCTIONS = (
    "reserve_agent_budget",
    "release_agent_budget_reservations",
    "extend_agent_budget_reservation",
    "sweep_agent_budget_reservations",
    "unhold_agent_budget_reservations",
)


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


def _only_new_tables(
    _object: object, name: str | None, type_: str, _reflected: bool, _to: object
) -> bool:
    return type_ != "table" or name in TABLES


def _model_drift(engine: Engine) -> list[Any]:
    with engine.connect() as conn:
        context = MigrationContext.configure(
            conn,
            opts={
                "include_object": _only_new_tables,
                "compare_type": True,
                "compare_server_default": True,
            },
        )
        # alembic_postgresql_enum, once imported by any test, adds
        # database-wide enum diffs that `include_object` cannot filter.
        return [
            diff
            for diff in compare_metadata(context, Base.metadata)
            if not (isinstance(diff, tuple) and diff[0] in _POSTGRESQL_ENUM_DIFFS)
        ]


def test_agent_budget_reservations_migration_round_trip() -> None:
    """Upgrade adds RLS tables and invoker functions that reserve and settle; downgrade removes them."""
    admin = create_engine(
        TEST_DB_CONFIG.sys_url_sync, isolation_level="AUTOCOMMIT", poolclass=NullPool
    )
    name = f"test_agent_budget_mig_{uuid.uuid4().hex[:8]}"
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        url = TEST_DB_CONFIG.test_url_sync.replace(TEST_DB_CONFIG.test_db_name, name)
        _alembic_ok(url, "upgrade", PREVIOUS_REVISION)
        _alembic_ok(url, "upgrade", MIGRATION_REVISION)

        engine = create_engine(url, poolclass=NullPool, isolation_level="AUTOCOMMIT")
        org_id, ws_id, call_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        try:
            assert _model_drift(engine) == []
            with engine.connect() as conn:
                rls = conn.execute(
                    text(
                        "SELECT relname, relrowsecurity"
                        " FROM pg_class WHERE relname = ANY(:tables)"
                    ),
                    {"tables": list(TABLES)},
                ).all()
                assert sorted(rls) == [(table, True) for table in TABLES]
                functions = conn.execute(
                    text(
                        "SELECT proname, prosecdef, proconfig FROM pg_proc"
                        " WHERE proname = ANY(:names)"
                    ),
                    {"names": list(FUNCTIONS)},
                ).all()
                assert {row.proname for row in functions} == set(FUNCTIONS)
                for row in functions:
                    assert row.prosecdef is False
                    assert "search_path=pg_catalog, pg_temp" in row.proconfig

                conn.execute(
                    text(
                        "INSERT INTO organization (id, name, slug, is_active)"
                        " VALUES (:org, 'o', :slug, true)"
                    ),
                    {"org": org_id, "slug": f"o-{org_id.hex[:8]}"},
                )
                conn.execute(
                    text(
                        "INSERT INTO workspace (id, name, organization_id)"
                        " VALUES (:ws, 'w', :org)"
                    ),
                    {"ws": ws_id, "org": org_id},
                )
                conn.execute(
                    text(
                        "INSERT INTO agent_budget (id, organization_id, scope_type,"
                        " scope_id, period, cap_usd)"
                        " VALUES (gen_random_uuid(), :org, 'organization', :org,"
                        " 'monthly', 10)"
                    ),
                    {"org": org_id},
                )
                conn.execute(text("SELECT set_config('app.rls_bypass', 'on', false)"))
                verdict = conn.execute(
                    text(
                        "SELECT public.reserve_agent_budget(:org, :ws, :call, :call,"
                        " NULL, NULL, :call, now(), 1, 10, 60)"
                    ),
                    {"org": org_id, "ws": ws_id, "call": call_id},
                ).scalar_one()
                assert verdict == "ok"
                assert (
                    conn.execute(
                        text(
                            "SELECT public.release_agent_budget_reservations(NULL,"
                            " ARRAY[CAST(:call AS uuid)])"
                        ),
                        {"call": call_id},
                    ).scalar_one()
                    == 1
                )
                assert conn.execute(
                    text(
                        "SELECT reserved_usd, reserved_tokens FROM agent_budget_balance"
                    )
                ).one() == (0, 0)
                conn.execute(
                    text("DELETE FROM workspace WHERE id = :ws"), {"ws": ws_id}
                )
                conn.execute(
                    text("DELETE FROM organization WHERE id = :org"), {"org": org_id}
                )
        finally:
            engine.dispose()

        _alembic_ok(url, "downgrade", PREVIOUS_REVISION)
        engine = create_engine(url, poolclass=NullPool)
        try:
            with engine.connect() as conn:
                assert (
                    conn.execute(
                        text(
                            "SELECT count(*) FROM pg_class WHERE relname = ANY(:tables)"
                        ),
                        {"tables": list(TABLES)},
                    ).scalar_one()
                    == 0
                )
                assert (
                    conn.execute(
                        text(
                            "SELECT count(*) FROM pg_proc WHERE proname = ANY(:names)"
                        ),
                        {"names": list(FUNCTIONS)},
                    ).scalar_one()
                    == 0
                )
        finally:
            engine.dispose()
        _alembic_ok(url, "upgrade", MIGRATION_REVISION)
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()
