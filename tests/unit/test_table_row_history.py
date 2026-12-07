"""End to end: every table row write records its change, and who made it.

Writes go through ``TablesService`` against real physical tables; the history
is read back through the ``GET /tables/{id}/rows/{row_id}/history`` route.
Partition maintenance runs the function the migration installs, in a database
of its own so its locks never meet other tests' writes.
"""

from __future__ import annotations

import hashlib
import importlib.util
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG
from tests.unit.change_actors import create_user, user_role
from tracecat import config
from tracecat.auth.types import Role
from tracecat.change_sets.enums import ChangeActorType
from tracecat.change_sets.values import MAX_VALUE_BYTES
from tracecat.db.models import Table, TableRowChange, User, Workspace
from tracecat.pagination import PageParams
from tracecat.tables import history_router
from tracecat.tables.enums import RowChangeOperation, SqlType
from tracecat.tables.row_change_partitions import maintain_partitions
from tracecat.tables.row_history import TableRowHistoryService
from tracecat.tables.schemas import (
    TableColumnCreate,
    TableCreate,
    TableRowHistoryRead,
    TableRowInsert,
    TableUpdate,
)
from tracecat.tables.service import TablesService

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("db")]

MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "alembic"
    / "versions"
    / "ac95f89a8d1d_add_table_row_changes.py"
)


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """No MinIO needed."""
    yield


@pytest.fixture
async def alice(session: AsyncSession) -> User:
    return await create_user(session, "alice")


@pytest.fixture
def role(svc_workspace: Workspace, alice: User) -> Role:
    return user_role(svc_workspace, alice)


@pytest.fixture
def tables(session: AsyncSession, role: Role) -> TablesService:
    return TablesService(session=session, role=role)


@pytest.fixture
async def table(tables: TablesService) -> Table:
    return await tables.create_table(
        TableCreate(
            name=f"alerts_{uuid.uuid4().hex[:6]}",
            columns=[
                TableColumnCreate(name="key", type=SqlType.TEXT, is_index=True),
                TableColumnCreate(name="severity", type=SqlType.TEXT),
                TableColumnCreate(name="score", type=SqlType.INTEGER),
                TableColumnCreate(name="blob", type=SqlType.JSONB),
            ],
        )
    )


async def _history(
    session: AsyncSession,
    role: Role,
    table_id: uuid.UUID,
    row_id: uuid.UUID,
    *,
    limit: int = 100,
    cursor: str | None = None,
) -> TableRowHistoryRead:
    return await history_router.list_row_history(
        role=role,
        session=session,
        table_id=table_id,
        row_id=row_id,
        limit=limit,
        cursor=cursor,
    )


def _user_values(values: dict[str, Any] | None) -> dict[str, Any] | None:
    """The values without the system columns."""
    if values is None:
        return None
    return {
        k: v for k, v in values.items() if k not in {"id", "created_at", "updated_at"}
    }


async def _lines(session: AsyncSession, table_id: uuid.UUID) -> list[TableRowChange]:
    return list(
        (
            await session.scalars(
                sa.select(TableRowChange)
                .where(TableRowChange.table_id == table_id)
                .order_by(TableRowChange.created_at, TableRowChange.id)
            )
        ).all()
    )


async def test_row_writes_record_their_changes_and_actor(
    session: AsyncSession, role: Role, alice: User, tables: TablesService, table: Table
) -> None:
    # Insert, then updates: only changed columns, and nothing for a no-op.
    row = await tables.insert_row(
        table, TableRowInsert(data={"key": "a", "severity": "low", "score": 1})
    )
    row_id = row["id"]
    await tables.update_row(table, row_id, {"severity": "low", "score": 2})
    await tables.update_row(table, row_id, {"severity": "low", "score": 2})
    # An upsert of an existing key is an update; of a new key, an insert.
    await tables.insert_row(
        table, TableRowInsert(data={"key": "a", "severity": "high"}, upsert=True)
    )
    new_row = await tables.insert_row(
        table, TableRowInsert(data={"key": "b", "severity": "low"}, upsert=True)
    )
    await tables.delete_row(table, row_id)

    page = await _history(session, role, table.id, row_id)
    assert [
        (line.operation, _user_values(line.old), _user_values(line.new))
        for line in reversed(page.items)
    ] == [
        ("insert", None, {"key": "a", "severity": "low", "score": 1, "blob": None}),
        ("update", {"score": 1}, {"score": 2}),
        ("update", {"severity": "low"}, {"severity": "high"}),
        ("delete", {"key": "a", "severity": "high", "score": 2, "blob": None}, None),
    ]
    # Whole rows carry the system columns too.
    inserted = page.items[-1].new
    assert inserted is not None and inserted["id"] == str(row_id)
    assert {"created_at", "updated_at"} <= set(inserted)
    new_page = await _history(session, role, table.id, new_row["id"])
    assert [line.operation for line in new_page.items] == ["insert"]

    # Each line names its actor, and the page names the people.
    for line in page.items:
        assert line.actor is not None
        assert line.actor.actor_type == ChangeActorType.USER
        assert line.actor.actor_id == alice.id
        assert line.actor.via is None
    assert [user.id for user in page.users] == [alice.id]

    # Pages go newest first, by cursor.
    first = await _history(session, role, table.id, row_id, limit=3)
    assert first.has_more and first.next_cursor is not None
    rest = await _history(session, role, table.id, row_id, cursor=first.next_cursor)
    assert [line.id for line in [*first.items, *rest.items]] == [
        line.id for line in page.items
    ]

    # Dropping a column deletes its current values, not the ones history holds.
    score = next(column for column in table.columns if column.name == "score")
    await tables.delete_column(score)
    kept = await _history(session, role, table.id, row_id)
    assert [line.id for line in kept.items] == [line.id for line in page.items]
    assert kept.items[0].old is not None and kept.items[0].old["score"] == 2

    # A deleted table's history is still readable by ID.
    await tables.delete_table(table)
    after = await _history(session, role, table.id, row_id)
    assert [line.id for line in after.items] == [line.id for line in page.items]


async def test_batch_writes_record_one_line_per_changed_row(
    session: AsyncSession, tables: TablesService, table: Table
) -> None:
    await tables.batch_insert_rows(
        table,
        [
            {"key": "a", "severity": "low", "score": 1},
            {"key": "b", "severity": "low", "score": 5},
        ],
    )
    # An update, an unchanged row, and an insert.
    await tables.batch_insert_rows(
        table,
        [
            {"key": "a", "severity": "high"},
            {"key": "b", "severity": "low"},
            {"key": "c", "severity": "low"},
        ],
        upsert=True,
    )
    keys = {
        line.row_id: line.new["key"]
        for line in await _lines(session, table.id)
        if line.operation == RowChangeOperation.INSERT and line.new is not None
    }
    ids = {key: row_id for row_id, key in keys.items()}
    # Only "b" changes.
    await tables.batch_update_rows(table, [ids["a"], ids["b"]], {"score": 1})
    await tables.batch_delete_rows(table, [ids["b"], ids["c"]])

    lines = await _lines(session, table.id)
    changes = sorted(
        (line.created_at, keys[line.row_id], str(line.operation), line.old, line.new)
        for line in lines
    )
    assert [change[1:3] for change in changes] == [
        ("a", "insert"),
        ("b", "insert"),
        ("a", "update"),
        ("c", "insert"),
        ("b", "update"),
        ("b", "delete"),
        ("c", "delete"),
    ]
    assert [change[3:] for change in changes if change[2] == "update"] == [
        ({"severity": "low"}, {"severity": "high"}),
        ({"score": 5}, {"score": 1}),
    ]
    assert [_user_values(change[3]) for change in changes if change[2] == "delete"] == [
        {"key": "b", "severity": "low", "score": 1, "blob": None},
        {"key": "c", "severity": "low", "score": None, "blob": None},
    ]
    # Each write is its own transaction, so its own change set.
    assert len({line.change_set_id for line in lines} - {None}) == 4


async def test_wide_batch_upserts_stay_within_the_bind_parameter_limit(
    session: AsyncSession, tables: TablesService
) -> None:
    # 1,000 rows of 40 values bind 40,000 parameters, over asyncpg's 32,767;
    # history adds each row's key again to find its old row.
    names = [f"c{i}" for i in range(39)]
    table = await tables.create_table(
        TableCreate(
            name=f"wide_{uuid.uuid4().hex[:6]}",
            columns=[
                TableColumnCreate(name="key", type=SqlType.TEXT, is_index=True),
                *(TableColumnCreate(name=name, type=SqlType.TEXT) for name in names),
            ],
        )
    )
    rows = [{"key": str(i), **dict.fromkeys(names, "v")} for i in range(1000)]

    assert await tables.batch_insert_rows(table, rows, upsert=True) == 1000

    assert len(await _lines(session, table.id)) == 1000


async def test_large_values_are_stored_as_a_stub(
    session: AsyncSession, tables: TablesService, table: Table
) -> None:
    blob = {"text": "x" * MAX_VALUE_BYTES}
    row = await tables.insert_row(
        table, TableRowInsert(data={"key": "a", "severity": "low", "blob": blob})
    )

    [line] = await _lines(session, table.id)
    assert line.new is not None
    # The other columns stay readable.
    assert line.new["key"] == "a" and line.new["id"] == str(row["id"])
    # The hash is over Postgres's JSON text of the value.
    encoded = ('{"text": "' + "x" * MAX_VALUE_BYTES + '"}').encode()
    assert line.new["blob"] == {
        "truncated": True,
        "sha256": hashlib.sha256(encoded).hexdigest(),
        "bytes": len(encoded),
    }


async def test_deeply_nested_values_are_served_as_a_stub(
    session: AsyncSession, tables: TablesService, table: Table, role: Role
) -> None:
    """A cell nested too deeply for Pydantic is stubbed when history is read.

    SQL caps cells by size only, so the line keeps the value and the reader
    stubs it; otherwise one such cell would fail the whole history page.
    """
    deep: Any = 1
    for _ in range(260):
        deep = {"a": deep}
    row = await tables.insert_row(
        table, TableRowInsert(data={"key": "a", "severity": "low", "blob": deep})
    )

    history = await TableRowHistoryService(session, role=role).list_row_history(
        table.id, row["id"], PageParams(limit=10)
    )
    dumped = history.model_dump(mode="json")
    blob = dumped["items"][0]["new"]["blob"]
    assert set(blob) == {"truncated", "sha256", "bytes"}
    assert blob["truncated"] is True
    assert len(blob["sha256"]) == 64
    int(blob["sha256"], 16)
    assert isinstance(blob["bytes"], int) and blob["bytes"] > 0
    assert dumped["items"][0]["new"]["key"] == "a"


async def test_history_can_be_turned_off_per_table_and_globally(
    session: AsyncSession,
    tables: TablesService,
    table: Table,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    table = await tables.update_table(table, TableUpdate(audit_enabled=False))
    assert table.audit_enabled is False
    row = await tables.insert_row(table, TableRowInsert(data={"key": "a"}))
    await tables.update_row(table, row["id"], {"score": 1})
    await tables.batch_insert_rows(table, [{"key": "a", "score": 2}], upsert=True)
    await tables.delete_row(table, row["id"])
    assert await _lines(session, table.id) == []

    table = await tables.update_table(table, TableUpdate(audit_enabled=True))
    monkeypatch.setattr(config, "TRACECAT__TABLE_ROW_AUDIT_ENABLED", False)
    await tables.insert_row(table, TableRowInsert(data={"key": "b"}))
    assert await _lines(session, table.id) == []

    monkeypatch.setattr(config, "TRACECAT__TABLE_ROW_AUDIT_ENABLED", True)
    await tables.insert_row(table, TableRowInsert(data={"key": "c"}))
    assert [line.operation for line in await _lines(session, table.id)] == [
        RowChangeOperation.INSERT
    ]


@pytest.fixture
async def partition_db() -> AsyncIterator[AsyncSession]:
    """A database holding only ``table_row_change``, set up as the migration does."""
    name = f"test_row_change_{uuid.uuid4().hex[:8]}"
    admin = sa.create_engine(
        TEST_DB_CONFIG.sys_url_sync, isolation_level="AUTOCOMMIT", poolclass=NullPool
    )
    with admin.connect() as conn:
        conn.execute(sa.text(f'CREATE DATABASE "{name}"'))
    spec = importlib.util.spec_from_file_location(MIGRATION.stem, MIGRATION)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    setup = sa.create_engine(
        TEST_DB_CONFIG.test_url_sync.replace(TEST_DB_CONFIG.test_db_name, name),
        poolclass=NullPool,
    )
    engine = create_async_engine(
        TEST_DB_CONFIG.test_url.replace(TEST_DB_CONFIG.test_db_name, name),
        poolclass=NullPool,
    )
    try:
        with setup.begin() as conn:
            # Just enough of ``workspace`` for the history's foreign key.
            conn.execute(sa.text("CREATE TABLE workspace (id uuid PRIMARY KEY)"))
            TableRowChange.metadata.tables[TableRowChange.__tablename__].create(conn)
            conn.execute(sa.text(migration.DEFAULT_PARTITION_SQL))
            conn.execute(sa.text(migration.PARTITION_FUNCTION_SQL))
            conn.execute(sa.text(migration.CREATE_PARTITIONS_SQL))
        setup.dispose()
        async with AsyncSession(engine) as session:
            yield session
    finally:
        await engine.dispose()
        with admin.connect() as conn:
            conn.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


async def test_partition_maintenance_adds_months_and_drops_expired_ones(
    partition_db: AsyncSession,
) -> None:
    session = partition_db
    # The database clock, which the partition function uses, so the expected
    # months can't drift at a month boundary.
    now = (await session.scalar(sa.text("SELECT now()"))).astimezone(UTC)
    # An expired month, and rows the default partition caught.
    await session.execute(
        sa.text(
            "CREATE TABLE public.table_row_change_p200001 "
            "PARTITION OF public.table_row_change "
            "FOR VALUES FROM ('2000-01-01+00') TO ('2000-02-01+00')"
        )
    )
    later = datetime(now.year + 1, now.month, 15, tzinfo=UTC)
    # Beyond every partition this test creates, so it stays in the default
    # partition, which the workspace delete must also reach.
    beyond = datetime(now.year + 3, now.month, 15, tzinfo=UTC)
    workspace_id = uuid.uuid4()
    await session.execute(
        sa.text("INSERT INTO workspace (id) VALUES (:id)"), {"id": workspace_id}
    )
    for created_at in (datetime(1999, 6, 1, tzinfo=UTC), later, beyond):
        session.add(
            TableRowChange(
                workspace_id=workspace_id,
                table_id=uuid.uuid4(),
                row_id=uuid.uuid4(),
                operation=RowChangeOperation.INSERT,
                created_at=created_at,
            )
        )
    await session.commit()

    await maintain_partitions(session, retention_days=365)
    # Twelve months ahead reaches the stray row, which moves out of the default.
    await session.execute(
        sa.text("SELECT public.maintain_table_row_change_partitions(12, 365)")
    )
    # Running again finds nothing to do.
    await maintain_partitions(session, retention_days=365)
    await session.commit()

    partitions = set(
        (
            await session.execute(
                sa.text(
                    "SELECT child.relname FROM pg_inherits AS link "
                    "JOIN pg_class AS child ON child.oid = link.inhrelid "
                    "WHERE link.inhparent = 'public.table_row_change'::regclass"
                )
            )
        ).scalars()
    )
    assert "table_row_change_p200001" not in partitions
    assert f"table_row_change_p{now:%Y%m}" in partitions
    assert f"table_row_change_p{later:%Y%m}" in partitions
    placed = (
        await session.execute(
            sa.text(
                "SELECT tableoid::regclass::text, created_at FROM table_row_change "
                "ORDER BY created_at"
            )
        )
    ).all()
    assert placed == [
        (f"table_row_change_p{later:%Y%m}", later),
        ("table_row_change_default", beyond),
    ]
    # New partitions get the workspace policy, so they can't be read around it.
    secured = (
        await session.execute(
            sa.text(
                "SELECT c.relrowsecurity, count(p.policyname) FROM pg_class AS c "
                "LEFT JOIN pg_policies AS p ON p.tablename = c.relname "
                "WHERE c.relname = :name GROUP BY c.relrowsecurity"
            ),
            {"name": f"table_row_change_p{later:%Y%m}"},
        )
    ).one()
    assert tuple(secured) == (True, 1)

    # Deleting the workspace deletes its history, in every partition.
    await session.execute(
        sa.text("DELETE FROM workspace WHERE id = :id"), {"id": workspace_id}
    )
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(TableRowChange))
        == 0
    )


@pytest.mark.parametrize(
    ("months_ahead", "retention_days"), [(-1, 365), (25, 365), (3, 0), (3, -30)]
)
async def test_partition_maintenance_rejects_unsafe_arguments(
    partition_db: AsyncSession, months_ahead: int, retention_days: int
) -> None:
    with pytest.raises(DBAPIError, match="must be"):
        await partition_db.execute(
            sa.text("SELECT public.maintain_table_row_change_partitions(:m, :d)"),
            {"m": months_ahead, "d": retention_days},
        )
