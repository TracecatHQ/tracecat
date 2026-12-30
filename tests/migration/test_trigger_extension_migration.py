"""Tests for the trigger extension tables and binding migration (3c1877c71824)."""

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
from sqlalchemy import Engine, create_engine, delete, func, select, text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG
from tracecat.db.models import (
    Base,
    EventOutbox,
    EventSource,
    Organization,
    Trigger,
    TriggerBinding,
    TriggerEmissionReceipt,
    TriggerExtensionConfig,
    Workflow,
)

MIGRATION_REVISION = "3c1877c71824"
PREVIOUS_REVISION = "18536cf3b5dd"
NEW_TABLES = {"trigger_extension_config", "trigger_emission_receipt"}
TOUCHED_TABLES = NEW_TABLES | {"trigger_binding", "event_outbox"}
_POSTGRESQL_ENUM_DIFFS = frozenset({"create_enum", "drop_enum", "change_enum_variants"})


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


def _alembic_ok(db_url: str, *args: str) -> None:
    result = _alembic(db_url, *args)
    assert result.returncode == 0, (
        f"alembic {' '.join(args)} failed:\n{result.stdout}\n{result.stderr}"
    )


@pytest.fixture(scope="module")
def db_url() -> Iterator[str]:
    """A fresh database migrated to this revision."""
    admin = create_engine(
        TEST_DB_CONFIG.sys_url_sync, isolation_level="AUTOCOMMIT", poolclass=NullPool
    )
    name = f"test_trigger_ext_{uuid.uuid4().hex[:8]}"
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        url = TEST_DB_CONFIG.test_url_sync.replace(TEST_DB_CONFIG.test_db_name, name)
        _alembic_ok(url, "upgrade", MIGRATION_REVISION)
        yield url
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


@pytest.fixture
def engine(db_url: str) -> Iterator[Engine]:
    engine = create_engine(db_url, poolclass=NullPool)
    try:
        yield engine
    finally:
        engine.dispose()


def _only_touched_tables(
    _object: object,
    name: str | None,
    type_: str,
    _reflected: bool,
    _compare_to: object,
) -> bool:
    return type_ != "table" or name in TOUCHED_TABLES


# ``trigger_emission_receipt`` indexes added by later revisions
# (d47282d4c0a0, c4b8e2f19a37), so revision 3c1877c71824's schema differs from
# the current models there.
_LATER_INDEXES = frozenset(
    {
        "ix_trigger_emission_receipt_created_at",
        "ix_trigger_emission_receipt_workspace_trigger_created_at",
    }
)


def _changed_later(diff: Any) -> bool:
    match diff:
        case ("add_index", item):
            return item.name in _LATER_INDEXES
    return False


def _model_drift(engine: Engine) -> list[Any]:
    with engine.connect() as conn:
        context = MigrationContext.configure(
            conn,
            opts={
                "include_object": _only_touched_tables,
                "compare_type": True,
                "compare_server_default": True,
            },
        )
        return [
            diff
            for diff in compare_metadata(context, Base.metadata)
            if not (isinstance(diff, tuple) and diff[0] in _POSTGRESQL_ENUM_DIFFS)
            and not _changed_later(diff)
        ]


def _rls_tables(engine: Engine) -> set[str]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT c.relname FROM pg_class c JOIN pg_policies p"
                " ON p.tablename = c.relname AND p.policyname = 'rls_policy_' || c.relname"
                " WHERE c.relrowsecurity AND c.relname = ANY(:names)"
                " AND p.cmd = 'ALL'"
                " AND p.qual LIKE '%workspace_id = %app.current_workspace_id%'"
                " AND p.with_check LIKE '%workspace_id = %app.current_workspace_id%'"
            ),
            {"names": list(NEW_TABLES)},
        )
        return set(rows.scalars())


def _workspaces(engine: Engine) -> tuple[uuid.UUID, uuid.UUID]:
    org, ws, other_ws = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    with Session(engine) as db, db.begin():
        db.add(Organization(id=org, name="o", slug=f"o-{org.hex}"))
        db.flush()
        db.execute(
            text(
                "INSERT INTO workspace (id, organization_id, name)"
                " VALUES (:ws, :org, 'w'), (:other_ws, :org, 'x')"
            ),
            {"ws": ws, "other_ws": other_ws, "org": org},
        )
    return ws, other_ws


def _trigger(ws: uuid.UUID, *, kind: str = "ext_custom", name: str = "t") -> Trigger:
    return Trigger(id=uuid.uuid4(), workspace_id=ws, kind=kind, name=name)


def _violated(exc: pytest.ExceptionInfo[IntegrityError]) -> str | None:
    # psycopg's Diagnostic is untyped here; constraint_name is always present.
    diag = getattr(exc.value.orig, "diag", None)
    return getattr(diag, "constraint_name", None)


def _refused(engine: Engine, row: Base, constraint: str) -> None:
    with pytest.raises(IntegrityError) as exc, Session(engine) as db, db.begin():
        db.add(row)
        db.flush()
    assert _violated(exc) == constraint


def _add(engine: Engine, *rows: Base) -> None:
    with Session(engine, expire_on_commit=False) as db, db.begin():
        for row in rows:
            db.add(row)
            db.flush()


def test_upgrade_matches_models_and_enables_rls(engine: Engine) -> None:
    assert _model_drift(engine) == []
    assert _rls_tables(engine) == NEW_TABLES


def test_rls_isolates_extension_config_and_receipts_by_workspace(
    engine: Engine,
) -> None:
    ws_a, ws_b = _workspaces(engine)
    trig_a, trig_b = _trigger(ws_a, name="a"), _trigger(ws_b, name="b")
    _add(
        engine,
        trig_a,
        trig_b,
        TriggerExtensionConfig(
            trigger_id=trig_a.id,
            workspace_id=ws_a,
            extension_name="sample_ext",
            kind="ext_custom",
            config={"k": "a"},
        ),
        TriggerExtensionConfig(
            trigger_id=trig_b.id,
            workspace_id=ws_b,
            extension_name="sample_ext",
            kind="ext_custom",
            config={"k": "b"},
        ),
        TriggerEmissionReceipt(
            workspace_id=ws_a,
            trigger_id=trig_a.id,
            emission_key="em-1",
            fingerprint="fp-a",
            generation=1,
        ),
        TriggerEmissionReceipt(
            workspace_id=ws_b,
            trigger_id=trig_b.id,
            emission_key="em-1",
            fingerprint="fp-b",
            generation=1,
        ),
    )

    role_name = f"rls_ext_test_{uuid.uuid4().hex[:8]}"
    with engine.begin() as conn:
        conn.execute(text(f'CREATE ROLE "{role_name}" NOLOGIN NOBYPASSRLS'))
        conn.execute(
            text(
                f"GRANT SELECT, INSERT, UPDATE, DELETE ON"
                f' trigger_extension_config, trigger_emission_receipt, "trigger"'
                f' TO "{role_name}"'
            )
        )
        conn.execute(
            text(
                f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public"
                f' TO "{role_name}"'
            )
        )
    try:
        with engine.begin() as conn:
            conn.execute(text(f'SET LOCAL ROLE "{role_name}"'))
            conn.execute(text("SELECT set_config('app.rls_bypass', 'off', true)"))
            conn.execute(
                text("SELECT set_config('app.current_workspace_id', '', true)")
            )
            assert (
                conn.scalars(
                    text("SELECT trigger_id FROM trigger_extension_config")
                ).all()
                == []
            )
            assert (
                conn.scalars(
                    text("SELECT trigger_id FROM trigger_emission_receipt")
                ).all()
                == []
            )

            conn.execute(
                text("SELECT set_config('app.current_workspace_id', :ws, true)"),
                {"ws": str(ws_a)},
            )
            assert conn.scalars(
                text("SELECT trigger_id FROM trigger_extension_config")
            ).all() == [trig_a.id]
            assert conn.scalars(
                text("SELECT trigger_id FROM trigger_emission_receipt")
            ).all() == [trig_a.id]

            # WITH CHECK blocks inserting a row for another workspace.
            with pytest.raises(ProgrammingError):
                conn.execute(
                    text(
                        "INSERT INTO trigger_emission_receipt"
                        " (workspace_id, trigger_id, emission_key)"
                        " VALUES (:ws, :tid, 'cross')"
                    ),
                    {"ws": ws_b, "tid": trig_b.id},
                )
    finally:
        with engine.begin() as conn:
            conn.execute(
                text(
                    f"REVOKE ALL ON trigger_extension_config,"
                    f' trigger_emission_receipt, "trigger" FROM "{role_name}"'
                )
            )
            conn.execute(
                text(f'REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM "{role_name}"')
            )
            conn.execute(text(f'DROP ROLE IF EXISTS "{role_name}"'))


def test_widened_binding_check_accepts_extension_and_rejects_malformed(
    engine: Engine,
) -> None:
    ws, other_ws = _workspaces(engine)
    source_trigger = _trigger(ws, kind="table", name="source")
    dest_trigger = _trigger(ws, kind="ext_custom", name="dest")
    foreign_trigger = _trigger(other_ws, kind="ext_custom", name="foreign")
    workflow = Workflow(id=uuid.uuid4(), workspace_id=ws, title="w", description="")
    preset_id = uuid.uuid4()
    _add(engine, source_trigger, dest_trigger, foreign_trigger, workflow)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO agent_preset"
                " (id, workspace_id, name, slug, model_name, model_provider, retries)"
                " VALUES (:id, :ws, 'p', :slug, 'm', 'p', 3)"
            ),
            {"id": preset_id, "ws": ws, "slug": f"p-{preset_id.hex}"},
        )

    def binding(**values: Any) -> TriggerBinding:
        return TriggerBinding(workspace_id=ws, trigger_id=source_trigger.id, **values)

    # Valid extension binding + valid built-in bindings succeed.
    _add(
        engine,
        binding(target_type="ext_sink", target_trigger_id=dest_trigger.id),
        binding(target_type="workflow", workflow_id=workflow.id),
        binding(target_type="agent", agent_preset_id=preset_id, instruction="handle"),
    )

    # Duplicate (trigger_id, target_trigger_id) is refused.
    _refused(
        engine,
        binding(target_type="ext_other", target_trigger_id=dest_trigger.id),
        "uq_trigger_binding_trigger_id_target_trigger_id",
    )

    # Cross-workspace target_trigger_id is refused.
    _refused(
        engine,
        binding(target_type="ext_sink", target_trigger_id=foreign_trigger.id),
        "fk_trigger_binding_target_trigger_id_workspace_id_trigger",
    )

    # Self-loop is refused.
    _refused(
        engine,
        binding(target_type="ext_sink", target_trigger_id=source_trigger.id),
        "ck_trigger_binding_target",
    )

    # Malformed extension target types and mixed columns are refused.
    for bad_type in ("", "BadType", "bad-type", "1bad"):
        _refused(
            engine,
            binding(target_type=bad_type, target_trigger_id=dest_trigger.id),
            "ck_trigger_binding_target",
        )
    _refused(
        engine,
        binding(target_type="ext_sink", target_trigger_id=None),
        "ck_trigger_binding_target",
    )
    _refused(
        engine,
        binding(
            target_type="ext_sink",
            target_trigger_id=dest_trigger.id,
            workflow_id=workflow.id,
        ),
        "ck_trigger_binding_target",
    )
    _refused(
        engine,
        binding(
            target_type="ext_sink",
            target_trigger_id=dest_trigger.id,
            instruction="nope",
        ),
        "ck_trigger_binding_target",
    )

    # Malformed built-in bindings are still refused (including setting target_trigger_id).
    _refused(
        engine,
        binding(
            target_type="workflow",
            workflow_id=workflow.id,
            target_trigger_id=dest_trigger.id,
        ),
        "ck_trigger_binding_target",
    )
    _refused(
        engine,
        binding(target_type="workflow", workflow_id=workflow.id, instruction="nope"),
        "ck_trigger_binding_target",
    )
    _refused(
        engine,
        binding(
            target_type="agent",
            agent_preset_id=preset_id,
            instruction="handle",
            target_trigger_id=dest_trigger.id,
        ),
        "ck_trigger_binding_target",
    )
    _refused(
        engine,
        binding(target_type="agent", agent_preset_id=preset_id),
        "ck_trigger_binding_target",
    )

    # Deleting the target trigger cascades its inbound extension binding.
    with Session(engine) as db, db.begin():
        db.execute(delete(Trigger).where(Trigger.id == dest_trigger.id))
    with Session(engine) as db:
        remaining = db.scalar(
            select(func.count())
            .select_from(TriggerBinding)
            .where(
                TriggerBinding.trigger_id == source_trigger.id,
                TriggerBinding.target_trigger_id.is_not(None),
            )
        )
    assert remaining == 0


def test_extension_tables_fks_and_outbox_partial_unique_index(engine: Engine) -> None:
    ws, other_ws = _workspaces(engine)
    trig_a = _trigger(ws, kind="ext_custom", name="a")
    trig_b = _trigger(ws, kind="ext_custom", name="b")
    foreign_trig = _trigger(other_ws, kind="ext_custom", name="f")
    source = EventSource(
        id=uuid.uuid4(),
        workspace_id=ws,
        kind="aws_sns",
        name="src",
        config={"topic_arn": f"arn:aws:sns:us-east-1:123456789012:{uuid.uuid4().hex}"},
        status="offline",
        subscription_status="pending",
        endpoint_token=uuid.uuid4().hex,
    )
    _add(engine, trig_a, trig_b, foreign_trig, source)

    # Same-workspace FK enforcement on config and receipt.
    _refused(
        engine,
        TriggerExtensionConfig(
            trigger_id=foreign_trig.id,
            workspace_id=ws,
            extension_name="sample_ext",
            kind="ext_custom",
        ),
        "fk_trigger_extension_config_trigger_id_workspace_id_trigger",
    )
    _refused(
        engine,
        TriggerEmissionReceipt(
            workspace_id=ws,
            trigger_id=foreign_trig.id,
            emission_key="k1",
        ),
        "fk_trigger_emission_receipt_trigger_id_workspace_id_trigger",
    )

    # Receipt uniqueness per (trigger_id, emission_key); distinct triggers may share a key.
    _add(
        engine,
        TriggerEmissionReceipt(
            workspace_id=ws, trigger_id=trig_a.id, emission_key="em-dup"
        ),
        TriggerEmissionReceipt(
            workspace_id=ws, trigger_id=trig_b.id, emission_key="em-dup"
        ),
    )
    _refused(
        engine,
        TriggerEmissionReceipt(
            workspace_id=ws, trigger_id=trig_a.id, emission_key="em-dup"
        ),
        "uq_trigger_emission_receipt_trigger_id_emission_key",
    )

    # Partial unique index on event_outbox (trigger_id, occurrence_key) WHERE trigger_id IS NOT NULL.
    _add(
        engine,
        EventOutbox(
            workspace_id=ws,
            kind="ext_custom",
            trigger_id=trig_a.id,
            occurrence_key="occ-1",
            payload={},
        ),
        EventOutbox(
            workspace_id=ws,
            kind="ext_custom",
            trigger_id=trig_b.id,
            occurrence_key="occ-1",
            payload={},
        ),
        # Source-backed event with trigger_id=None is unaffected by the partial index.
        EventOutbox(
            workspace_id=ws,
            kind="object_storage",
            source_id=source.id,
            occurrence_key="occ-1",
            payload={},
        ),
    )
    _refused(
        engine,
        EventOutbox(
            workspace_id=ws,
            kind="ext_custom",
            trigger_id=trig_a.id,
            occurrence_key="occ-1",
            payload={},
        ),
        "uq_event_outbox_trigger_id_occurrence_key",
    )

    # Deleting trigger cascades extension config and receipts.
    _add(
        engine,
        TriggerExtensionConfig(
            trigger_id=trig_a.id,
            workspace_id=ws,
            extension_name="sample_ext",
            kind="ext_custom",
        ),
    )
    with Session(engine) as db, db.begin():
        db.execute(delete(Trigger).where(Trigger.id == trig_a.id))
    with Session(engine) as db:
        assert db.get(TriggerExtensionConfig, trig_a.id) is None
        assert (
            db.scalar(
                select(func.count())
                .select_from(TriggerEmissionReceipt)
                .where(TriggerEmissionReceipt.trigger_id == trig_a.id)
            )
            == 0
        )


def test_retry_upgrade_preserves_valid_unique_indexes(
    db_url: str, engine: Engine
) -> None:
    """Retrying upgrade after step 2 leaves already-valid indexes in place."""
    index_names = (
        "uq_event_outbox_trigger_id_occurrence_key",
        "uq_trigger_binding_trigger_id_target_trigger_id",
        "ix_trigger_binding_target_trigger_id",
    )

    def _oids() -> dict[str, int]:
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT relname, oid::bigint FROM pg_class"
                    " WHERE relname = ANY(:names) AND pg_table_is_visible(oid)"
                ),
                {"names": list(index_names)},
            ).all()
            return {name: int(oid) for name, oid in rows}

    before = _oids()
    assert set(before) == set(index_names)

    # Simulate a retry after step 2 built valid indexes: stamp back to previous
    # revision and re-run upgrade.
    _alembic_ok(db_url, "stamp", PREVIOUS_REVISION)
    _alembic_ok(db_url, "upgrade", MIGRATION_REVISION)

    assert _oids() == before
    assert _model_drift(engine) == []


def test_downgrade_refuses_active_trigger_bindings_and_round_trips(
    db_url: str, engine: Engine
) -> None:
    ws, _ = _workspaces(engine)
    source_trigger = _trigger(ws, kind="table", name="src")
    dest_trigger = _trigger(ws, kind="ext_custom", name="dst")
    binding = TriggerBinding(
        workspace_id=ws,
        trigger_id=source_trigger.id,
        target_type="ext_sink",
        target_trigger_id=dest_trigger.id,
    )
    _add(engine, source_trigger, dest_trigger, binding)

    # Downgrade refuses while a binding feeds another trigger.
    blocked = _alembic(db_url, "downgrade", PREVIOUS_REVISION)
    assert blocked.returncode != 0
    assert "Cannot downgrade" in (blocked.stdout + blocked.stderr)

    # Remove the extension binding; downgrade then succeeds cleanly.
    with Session(engine) as db, db.begin():
        db.execute(delete(TriggerBinding).where(TriggerBinding.id == binding.id))

    _alembic_ok(db_url, "downgrade", PREVIOUS_REVISION)
    with engine.connect() as conn:
        for tbl in NEW_TABLES:
            assert conn.scalar(text("SELECT to_regclass(:t)"), {"t": tbl}) is None
        col = conn.scalar(
            text(
                "SELECT column_name FROM information_schema.columns"
                " WHERE table_name = 'trigger_binding'"
                " AND column_name = 'target_trigger_id'"
            )
        )
        assert col is None

    # Re-upgrading back to this revision restores zero model drift and RLS.
    _alembic_ok(db_url, "upgrade", MIGRATION_REVISION)
    assert _model_drift(engine) == []
    assert _rls_tables(engine) == NEW_TABLES
