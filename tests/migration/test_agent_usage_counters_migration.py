"""Tests for the agent usage counters migration (d7f3b8c2a194)."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG
from tracecat.db.models import (
    AgentPreset,
    AgentSession,
    Organization,
    Workspace,
)

MIGRATION_REVISION = "d7f3b8c2a194"
PREVIOUS_REVISION = "7e170362a768"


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


def test_agent_usage_counters_migration_backfill_concurrent_indexes_and_queue() -> None:
    """Upgrade builds valid partition indexes, creates the rollup queue and trigger, and backfills."""
    admin = create_engine(
        TEST_DB_CONFIG.sys_url_sync, isolation_level="AUTOCOMMIT", poolclass=NullPool
    )
    name = f"test_agent_usage_mig_{uuid.uuid4().hex[:8]}"
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        url = TEST_DB_CONFIG.test_url_sync.replace(TEST_DB_CONFIG.test_db_name, name)
        _alembic_ok(url, "upgrade", PREVIOUS_REVISION)

        engine = create_engine(url, poolclass=NullPool)
        org_id = uuid.uuid4()
        ws_id = uuid.uuid4()
        preset_a, preset_b, preset_c, preset_d = (
            uuid.uuid4(),
            uuid.uuid4(),
            uuid.uuid4(),
            uuid.uuid4(),
        )
        root_reassigned = uuid.uuid4()
        child_of_b = uuid.uuid4()
        root_no_preset = uuid.uuid4()
        child_of_null = uuid.uuid4()
        deleted_session_id = uuid.uuid4()

        try:
            with Session(engine) as s:
                s.add(Organization(id=org_id, name="org", slug=f"org-{org_id.hex[:8]}"))
                s.flush()
                s.add(Workspace(id=ws_id, organization_id=org_id, name="ws"))
                s.flush()
                for pid, slug in [
                    (preset_a, "pa"),
                    (preset_b, "pb"),
                    (preset_c, "pc"),
                    (preset_d, "pd"),
                ]:
                    s.add(
                        AgentPreset(
                            id=pid,
                            workspace_id=ws_id,
                            name=slug,
                            slug=slug,
                            model_name="claude",
                            model_provider="anthropic",
                            instructions="",
                        )
                    )
                s.flush()
                s.add_all(
                    [
                        AgentSession(
                            id=root_reassigned,
                            workspace_id=ws_id,
                            title="root-reassigned",
                            entity_type="chat",
                            entity_id=ws_id,
                            agent_preset_id=preset_b,
                            spawned_by_session_id=None,
                            created_at=datetime(2025, 6, 15, tzinfo=UTC),
                        ),
                        AgentSession(
                            id=child_of_b,
                            workspace_id=ws_id,
                            title="child-of-b",
                            entity_type="chat",
                            entity_id=ws_id,
                            agent_preset_id=preset_c,
                            spawned_by_session_id=root_reassigned,
                            created_at=datetime(2025, 6, 15, tzinfo=UTC),
                        ),
                        AgentSession(
                            id=root_no_preset,
                            workspace_id=ws_id,
                            title="root-no-preset",
                            entity_type="chat",
                            entity_id=ws_id,
                            agent_preset_id=None,
                            spawned_by_session_id=None,
                        ),
                        AgentSession(
                            id=child_of_null,
                            workspace_id=ws_id,
                            title="child-of-null",
                            entity_type="chat",
                            entity_id=ws_id,
                            agent_preset_id=preset_d,
                            spawned_by_session_id=root_no_preset,
                        ),
                    ]
                )
                s.flush()
                # Seed pre-migration ledger rows: inline subagent inside root session,
                # spawned child of root_reassigned, and spawned child of presetless root.
                s.execute(
                    text(
                        """
                        INSERT INTO agent_usage_event (
                          organization_id, workspace_id, session_id, agent_preset_id,
                          service_id, model_provider, model_name, input_tokens, output_tokens,
                          cache_read_tokens, cache_write_tokens, cost_usd, created_at
                        ) VALUES
                          (:org, :ws, :root_r, :pa, 'agent', 'anthropic', 'claude', 100, 50, 0, 0, 0.10, now()),
                          (:org, :ws, :child_b, :pc, 'agent', 'anthropic', 'claude', 200, 50, 0, 0, 0.20, now()),
                          (:org, :ws, :child_n, :pd, 'agent', 'anthropic', 'claude', 300, 50, 0, 0, 0.30, now())
                        """
                    ),
                    {
                        "org": org_id,
                        "ws": ws_id,
                        "root_r": root_reassigned,
                        "child_b": child_of_b,
                        "child_n": child_of_null,
                        "pa": preset_a,
                        "pc": preset_c,
                        "pd": preset_d,
                    },
                )
                s.commit()

            _alembic_ok(url, "upgrade", MIGRATION_REVISION)

            with engine.begin() as conn:
                # Both partitioned parent indexes are valid after concurrent attach.
                valid_indexes = {
                    row[0]: row[1]
                    for row in conn.execute(
                        text(
                            """
                            SELECT c.relname, i.indisvalid
                            FROM pg_class c
                            JOIN pg_namespace ns ON ns.oid = c.relnamespace
                            JOIN pg_index i ON i.indexrelid = c.oid
                            WHERE ns.nspname = 'public'
                              AND c.relname IN (
                                'ix_agent_usage_event_org_workspace_created_at',
                                'ix_agent_usage_event_org_root_session',
                                'ix_agent_usage_event_org_session',
                                'uq_agent_usage_event_call_id_created_at'
                              )
                            """
                        )
                    ).all()
                }
                assert valid_indexes == {
                    "ix_agent_usage_event_org_workspace_created_at": True,
                    "ix_agent_usage_event_org_root_session": True,
                    "ix_agent_usage_event_org_session": True,
                    "uq_agent_usage_event_call_id_created_at": True,
                }
                counter_predicates = {
                    row[0]: row[1]
                    for row in conn.execute(
                        text(
                            """
                            SELECT c.relname, pg_get_expr(idx.indpred, idx.indrelid)
                            FROM pg_index idx
                            JOIN pg_class c ON c.oid = idx.indexrelid
                            WHERE c.relname IN (
                                'ix_agent_usage_counter_org_period_scope',
                                'ix_agent_usage_counter_org_workspace_period'
                            )
                            """
                        )
                    ).all()
                }
                assert set(counter_predicates) == {
                    "ix_agent_usage_counter_org_period_scope",
                    "ix_agent_usage_counter_org_workspace_period",
                }
                for expr in counter_predicates.values():
                    assert expr is not None and "session" in expr

                # Decided rule: subagent/event rows on a root session count against the
                # root session's preset (preset B = 100 + 200 = 300); A, C, and D get none.
                assert (
                    conn.scalar(
                        text(
                            "SELECT input_tokens FROM agent_usage_counter "
                            "WHERE scope_type = 'agent_preset' AND scope_id = :sid"
                        ),
                        {"sid": preset_b},
                    )
                    == 300
                )
                assert (
                    conn.scalar(
                        text(
                            "SELECT COUNT(*) FROM agent_usage_counter "
                            "WHERE scope_type = 'agent_preset' AND scope_id IN (:pa, :pc, :pd)"
                        ),
                        {"pa": preset_a, "pc": preset_c, "pd": preset_d},
                    )
                    == 0
                )

                # Backfill aggregates all retained ledger rows atomically into counters.
                assert conn.execute(
                    text(
                        "SELECT SUM(input_tokens), SUM(cost_usd) FROM agent_usage_counter "
                        "WHERE scope_type = 'session' AND scope_id = :sid"
                    ),
                    {"sid": root_reassigned},
                ).one() == (300, Decimal("0.30"))
                assert (
                    conn.scalar(
                        text(
                            "SELECT input_tokens FROM agent_usage_counter "
                            "WHERE scope_type = 'organization' AND scope_id = :org "
                            "AND period_start = date_trunc('month', now() AT TIME ZONE 'UTC')::date"
                        ),
                        {"org": org_id},
                    )
                    == 600
                )

                # No synchronous counter trigger; the queue trigger feeds the rollup.
                assert (
                    conn.scalar(
                        text(
                            "SELECT COUNT(*) FROM pg_trigger "
                            "WHERE tgname = 'trg_agent_usage_event_counter_sync'"
                        )
                    )
                    == 0
                )
                assert (
                    conn.scalar(
                        text(
                            "SELECT to_regprocedure('public.sync_agent_usage_counter()')"
                        )
                    )
                    is None
                )
                assert (
                    conn.scalar(
                        text(
                            "SELECT relrowsecurity FROM pg_class "
                            "WHERE relname = 'agent_usage_pending'"
                        )
                    )
                    is True
                )
                assert (
                    conn.scalar(
                        text(
                            "SELECT COUNT(*) FROM pg_trigger "
                            "WHERE tgname = 'trg_agent_usage_event_queue_rollup'"
                        )
                    )
                    > 0
                )
                # Backfilled rows are not queued again.
                assert (
                    conn.scalar(text("SELECT COUNT(*) FROM agent_usage_pending")) == 0
                )
                # A new ledger row is queued, not added to counters synchronously.
                conn.execute(
                    text(
                        """
                        INSERT INTO agent_usage_event (
                          organization_id, workspace_id, session_id, root_session_id,
                          agent_preset_id, root_preset_id, call_id, service_id,
                          model_provider, model_name, input_tokens, output_tokens,
                          cache_read_tokens, cache_write_tokens, cost_usd, created_at
                        ) VALUES (
                          :org, :ws, :deleted, :deleted, NULL, NULL, :cid, 'agent',
                          'anthropic', 'claude', 25, 5, 0, 0, 0.02, now()
                        )
                        """
                    ),
                    {
                        "org": org_id,
                        "ws": ws_id,
                        "deleted": deleted_session_id,
                        "cid": uuid.uuid4(),
                    },
                )
                assert (
                    conn.scalar(
                        text(
                            "SELECT COUNT(*) FROM agent_usage_counter "
                            "WHERE scope_type = 'session' AND scope_id = :sid"
                        ),
                        {"sid": deleted_session_id},
                    )
                    == 0
                )
                assert (
                    conn.scalar(text("SELECT COUNT(*) FROM agent_usage_pending")) == 1
                )

            _alembic_ok(url, "downgrade", PREVIOUS_REVISION)
            _alembic_ok(url, "upgrade", MIGRATION_REVISION)
        finally:
            engine.dispose()
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()
