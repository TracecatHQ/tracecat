"""Tests for the event source, trigger, binding and event outbox migration."""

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
from sqlalchemy import (
    Engine,
    column,
    create_engine,
    delete,
    func,
    insert,
    select,
    table,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG
from tracecat.db.models import (
    Base,
    ObjectStorageTrigger,
    Organization,
    Trigger,
    Workflow,
    Workspace,
)

MIGRATION_REVISION = "d55f7e6e72a2"
PREVIOUS_REVISION = "e573b3acd133"
TABLES = {
    "event_source",
    "trigger",
    "object_storage_trigger",
    "trigger_binding",
    "event_outbox",
}
_POSTGRESQL_ENUM_DIFFS = frozenset({"create_enum", "drop_enum", "change_enum_variants"})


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


@pytest.fixture(scope="module")
def db_url() -> Iterator[str]:
    """A fresh database migrated to this revision.

    Every test leaves it at this revision, so tests can run in any order.
    """
    admin = create_engine(
        TEST_DB_CONFIG.sys_url_sync, isolation_level="AUTOCOMMIT", poolclass=NullPool
    )
    name = f"test_trigger_tables_{uuid.uuid4().hex[:8]}"
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        url = TEST_DB_CONFIG.test_url_sync.replace(TEST_DB_CONFIG.test_db_name, name)
        _alembic(url, "upgrade", MIGRATION_REVISION)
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


def _only_trigger_tables(
    _object: object,
    name: str | None,
    type_: str,
    _reflected: bool,
    _compare_to: object,
) -> bool:
    return type_ != "table" or name in TABLES


def _model_drift(engine: Engine) -> list[Any]:
    with engine.connect() as conn:
        context = MigrationContext.configure(
            conn,
            opts={
                "include_object": _only_trigger_tables,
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
            and not _changed_later(diff)
        ]


# ``event_outbox``, ``event_source``, and ``trigger_binding`` columns/indexes
# later revisions changed (1fc19228fcb7, 98a1dd3d1cb8, a4c8e2f7d103,
# 3c1877c71824), so this revision's schema differs from the models there.
_LATER_OUTBOX_COLUMNS = frozenset({"trigger_id", "source_id", "chain"})
_LATER_SOURCE_COLUMNS = frozenset(
    {"provisioning_status", "provisioning_error", "deleted_at"}
)
_LATER_BINDING_COLUMNS = frozenset({"target_trigger_id"})
_LATER_KEYS = frozenset(
    {
        "fk_event_outbox_trigger_id_workspace_id_trigger",
        "ck_event_outbox_source_or_trigger",
        "ix_event_outbox_trigger_id",
        "ix_event_source_provisioning_work",
        "uq_event_outbox_trigger_id_occurrence_key",
        "fk_trigger_binding_target_trigger_id_workspace_id_trigger",
        "uq_trigger_binding_trigger_id_target_trigger_id",
        "ix_trigger_binding_target_trigger_id",
    }
)


def _changed_later(diff: Any) -> bool:
    # A column diff is a tuple, or a list of modify tuples for one column.
    first = diff[0] if isinstance(diff, list) else diff
    match first:
        case ("add_column", _, "event_outbox", column):
            return column.name in _LATER_OUTBOX_COLUMNS
        case ("add_column", _, "event_source", column):
            return column.name in _LATER_SOURCE_COLUMNS
        case ("add_column", _, "trigger_binding", column):
            return column.name in _LATER_BINDING_COLUMNS
        case ("modify_nullable", _, "event_outbox", column, *_):
            return column in _LATER_OUTBOX_COLUMNS
        case ("add_fk" | "add_index" | "add_constraint", item):
            return item.name in _LATER_KEYS
    return False


def _tables(engine: Engine) -> set[str]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                " AND tablename = ANY(:names)"
            ),
            {"names": list(TABLES)},
        )
        return set(rows.scalars())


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
            {"names": list(TABLES)},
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


# ``event_source`` as this revision created it. The model also maps lifecycle
# columns added by a later revision (a4c8e2f7d103), which the ORM would insert
# and select here, so these tests write and read source rows with Core.
_SOURCE = table(
    "event_source",
    column("id"),
    column("workspace_id"),
    column("surrogate_id"),
    column("kind"),
    column("name"),
    column("config", JSONB),
    column("status"),
    column("subscription_status"),
    column("subscription_ref"),
    column("endpoint_token"),
)


def _source(ws: uuid.UUID, topic: str = "t") -> dict[str, Any]:
    """An event_source row to insert; ``_add`` sets its ``surrogate_id``."""
    return {
        "_table": _SOURCE,
        "id": uuid.uuid4(),
        "workspace_id": ws,
        "kind": "aws_sns",
        "name": "bucket",
        "config": {"topic_arn": f"arn:aws:sns:us-east-1:123456789012:{topic}"},
        "status": "offline",
        "subscription_status": "pending",
        "endpoint_token": uuid.uuid4().hex,
    }


def _trigger(ws: uuid.UUID) -> Trigger:
    return Trigger(id=uuid.uuid4(), workspace_id=ws, kind="object_storage", name="t")


def _settings(trigger: Trigger, source_id: uuid.UUID) -> ObjectStorageTrigger:
    return ObjectStorageTrigger(
        trigger_id=trigger.id, workspace_id=trigger.workspace_id, source_id=source_id
    )


# ``event_outbox`` as this revision created it. The model also maps columns a
# later revision added (9ee742b54399), which the ORM would insert and select
# here, so these tests write and read outbox rows with Core.
_OUTBOX = table(
    "event_outbox",
    column("id"),
    column("workspace_id"),
    column("kind"),
    column("source_id"),
    column("occurrence_key"),
    column("payload", JSONB),
    column("next_attempt_at"),
    column("attempts"),
)


def _event(ws: uuid.UUID, source_id: uuid.UUID, key: str) -> dict[str, Any]:
    """An outbox row to insert; ``_add`` sets its ``id``."""
    return {
        "_table": _OUTBOX,
        "kind": "object_storage",
        "workspace_id": ws,
        "source_id": source_id,
        "occurrence_key": key,
        "payload": {},
    }


# ``trigger_binding`` as this revision created it. The model also maps
# ``target_trigger_id`` added by a later revision (3c1877c71824), which the ORM
# would insert and select here, so these tests write and read bindings with Core.
_BINDING = table(
    "trigger_binding",
    column("id"),
    column("workspace_id"),
    column("trigger_id"),
    column("target_type"),
    column("workflow_id"),
    column("agent_preset_id"),
    column("instruction"),
    column("status"),
)


def _binding(
    ws: uuid.UUID,
    trigger_id: uuid.UUID,
    *,
    target_type: str,
    workflow_id: uuid.UUID | None = None,
    agent_preset_id: uuid.UUID | None = None,
    instruction: str | None = None,
) -> dict[str, Any]:
    return {
        "_table": _BINDING,
        "id": uuid.uuid4(),
        "workspace_id": ws,
        "trigger_id": trigger_id,
        "target_type": target_type,
        "workflow_id": workflow_id,
        "agent_preset_id": agent_preset_id,
        "instruction": instruction,
        "status": "online",
    }


def _write(db: Session, row: Base | dict[str, Any]) -> None:
    if isinstance(row, dict):
        tbl = row["_table"]
        if tbl is _SOURCE:
            values = {
                k: v for k, v in row.items() if k not in ("_table", "surrogate_id")
            }
            row["surrogate_id"] = db.execute(
                insert(_SOURCE).values(**values).returning(_SOURCE.c.surrogate_id)
            ).scalar_one()
        elif tbl is _BINDING:
            values = {k: v for k, v in row.items() if k != "_table"}
            db.execute(insert(_BINDING).values(**values))
        else:
            values = {k: v for k, v in row.items() if k not in ("_table", "id")}
            row["id"] = db.execute(
                insert(_OUTBOX).values(**values).returning(_OUTBOX.c.id)
            ).scalar_one()
    else:
        db.add(row)
        db.flush()


def _violated(exc: pytest.ExceptionInfo[IntegrityError]) -> str | None:
    # psycopg's Diagnostic is untyped here; constraint_name is always present.
    diag = getattr(exc.value.orig, "diag", None)
    return getattr(diag, "constraint_name", None)


def _refused(engine: Engine, row: Base | dict[str, Any], constraint: str) -> None:
    with pytest.raises(IntegrityError) as exc, Session(engine) as db, db.begin():
        _write(db, row)
    assert _violated(exc) == constraint


def _add(engine: Engine, *rows: Base | dict[str, Any]) -> None:
    """Insert rows in order, one flush each, so parents land first."""
    with Session(engine, expire_on_commit=False) as db, db.begin():
        for row in rows:
            _write(db, row)


def test_upgrade_matches_the_models_and_downgrades(db_url: str, engine: Engine) -> None:
    assert _model_drift(engine) == []
    assert _rls_tables(engine) == TABLES

    _alembic(db_url, "downgrade", PREVIOUS_REVISION)
    assert _tables(engine) == set()
    _alembic(db_url, "upgrade", MIGRATION_REVISION)
    assert _tables(engine) == TABLES
    assert _model_drift(engine) == []


def test_children_stay_in_their_parents_workspace(engine: Engine) -> None:
    ws, other_ws = _workspaces(engine)
    source, trigger = _source(ws), _trigger(ws)
    preset_id = uuid.uuid4()
    _add(engine, source, trigger)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO agent_preset"
                " (id, workspace_id, name, slug, model_name, model_provider, retries)"
                " VALUES (:id, :ws, 'p', :slug, 'm', 'p', 3)"
            ),
            {"id": preset_id, "ws": other_ws, "slug": f"p-{preset_id.hex}"},
        )

    foreign_trigger = _trigger(other_ws)
    _add(engine, foreign_trigger)
    _refused(
        engine,
        _settings(foreign_trigger, source["id"]),
        "fk_object_storage_trigger_source_id_workspace_id_event_source",
    )
    # The source is in other_ws, so only the trigger key can refuse this row.
    foreign_source = _source(other_ws, "foreign")
    _add(engine, foreign_source)
    _refused(
        engine,
        ObjectStorageTrigger(
            trigger_id=trigger.id,
            workspace_id=other_ws,
            source_id=foreign_source["id"],
        ),
        "fk_object_storage_trigger_trigger_id_workspace_id_trigger",
    )
    foreign_workflow = Workflow(
        id=uuid.uuid4(), workspace_id=other_ws, title="theirs", description=""
    )
    _add(engine, foreign_workflow)
    _refused(
        engine,
        _binding(
            ws,
            trigger.id,
            target_type="workflow",
            workflow_id=foreign_workflow.id,
        ),
        "fk_trigger_binding_workflow_id_workspace_id_workflow",
    )
    _refused(
        engine,
        _binding(
            other_ws,
            trigger.id,
            target_type="agent",
            agent_preset_id=preset_id,
            instruction="i",
        ),
        "fk_trigger_binding_trigger_id_workspace_id_trigger",
    )
    _refused(
        engine,
        _binding(
            ws,
            trigger.id,
            target_type="agent",
            agent_preset_id=preset_id,
            instruction="i",
        ),
        "fk_trigger_binding_agent_preset_id_workspace_id_agent_preset",
    )
    _refused(
        engine,
        _event(other_ws, source["id"], "k" * 64),
        "fk_event_outbox_source_id_workspace_id_event_source",
    )


def test_settings_follow_their_trigger_and_hold_their_source(engine: Engine) -> None:
    ws, _ = _workspaces(engine)
    source, trigger = _source(ws), _trigger(ws)
    _add(engine, source, trigger, _settings(trigger, source["id"]))

    # A source with triggers is not deleted out from under them.
    with pytest.raises(IntegrityError) as exc, Session(engine) as db, db.begin():
        db.execute(delete(_SOURCE).where(_SOURCE.c.id == source["id"]))
    assert (
        _violated(exc)
        == "fk_object_storage_trigger_source_id_workspace_id_event_source"
    )

    with Session(engine) as db, db.begin():
        db.execute(delete(Trigger).where(Trigger.id == trigger.id))
    with Session(engine) as db:
        assert db.get(ObjectStorageTrigger, trigger.id) is None
        assert (
            db.scalar(
                select(_SOURCE.c.id).where(
                    _SOURCE.c.surrogate_id == source["surrogate_id"]
                )
            )
            is not None
        )


def test_deleting_a_workspace_removes_everything(engine: Engine) -> None:
    ws, _ = _workspaces(engine)
    source, trigger = _source(ws), _trigger(ws)
    _add(
        engine,
        source,
        trigger,
        _settings(trigger, source["id"]),
        _event(ws, source["id"], "c" * 64),
    )

    with Session(engine) as db, db.begin():
        db.execute(delete(Workspace).where(Workspace.id == ws))
    with Session(engine) as db:
        assert db.get(ObjectStorageTrigger, trigger.id) is None
        assert (
            db.scalar(
                select(func.count())
                .select_from(_SOURCE)
                .where(_SOURCE.c.workspace_id == ws)
            )
            == 0
        )


def test_binding_target_shape_and_uniqueness(engine: Engine) -> None:
    ws, _ = _workspaces(engine)
    trigger = _trigger(ws)
    workflow = Workflow(id=uuid.uuid4(), workspace_id=ws, title="w", description="")
    _add(
        engine,
        workflow,
        trigger,
        _binding(
            ws,
            trigger.id,
            target_type="workflow",
            workflow_id=workflow.id,
        ),
    )

    def binding(**values: Any) -> dict[str, Any]:
        return _binding(ws, trigger.id, **values)

    # A workflow binding carries no instruction; an agent binding needs one.
    _refused(
        engine,
        binding(target_type="workflow", workflow_id=workflow.id, instruction="i"),
        "ck_trigger_binding_target",
    )
    _refused(
        engine,
        binding(target_type="agent", workflow_id=workflow.id),
        "ck_trigger_binding_target",
    )
    _refused(
        engine,
        binding(target_type="workflow", workflow_id=workflow.id),
        "uq_trigger_binding_trigger_id_workflow_id",
    )

    # Deleting the workflow removes its binding.
    with Session(engine) as db, db.begin():
        db.execute(delete(Workflow).where(Workflow.id == workflow.id))
    with Session(engine) as db:
        count = db.scalar(
            select(func.count())
            .select_from(_BINDING)
            .where(_BINDING.c.trigger_id == trigger.id)
        )
    assert count == 0


def test_outbox_rows_are_unique_per_source_and_default_ready(engine: Engine) -> None:
    ws, other_ws = _workspaces(engine)
    source, other_source = _source(ws), _source(other_ws)
    key = "a" * 64
    first, second = (
        _event(ws, source["id"], key),
        _event(other_ws, other_source["id"], key),
    )
    # Another workspace subscribed to the same feed gets its own row.
    _add(engine, source, other_source, first, second)
    assert second["id"] > first["id"]

    _refused(
        engine,
        _event(ws, source["id"], key),
        "uq_event_outbox_source_id_occurrence_key",
    )

    with Session(engine) as db, db.begin():
        next_attempt_at, attempts = db.execute(
            select(_OUTBOX.c.next_attempt_at, _OUTBOX.c.attempts).where(
                _OUTBOX.c.id == first["id"]
            )
        ).one()
        assert next_attempt_at is not None
        assert attempts == 0
        # A stopped row is never ready again.
        db.execute(
            update(_OUTBOX)
            .where(_OUTBOX.c.id == first["id"])
            .values(next_attempt_at=None)
        )
    with Session(engine) as db:
        ready = db.scalars(
            select(_OUTBOX.c.id).where(
                _OUTBOX.c.workspace_id == ws,
                _OUTBOX.c.next_attempt_at <= func.now(),
            )
        ).all()
    assert ready == []

    # Deleting a source drops its queued events.
    with Session(engine) as db, db.begin():
        db.execute(delete(_SOURCE).where(_SOURCE.c.id == other_source["id"]))
    with Session(engine) as db:
        assert (
            db.scalar(select(_OUTBOX.c.id).where(_OUTBOX.c.id == second["id"])) is None
        )


def test_one_source_per_sns_topic_per_workspace(engine: Engine) -> None:
    ws, other_ws = _workspaces(engine)
    _add(engine, _source(ws, "shared"), _source(other_ws, "shared"))
    _refused(engine, _source(ws, "shared"), "uq_event_source_aws_sns_topic")
