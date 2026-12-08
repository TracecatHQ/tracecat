"""End to end: every table and column schema change records an event.

Drives the real tables service against Postgres through a table's whole
life, then reads its history back through the public API after the table is
deleted. Each event names who made the change; row values are never kept.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any, get_args

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.dependencies import WorkspaceActorRouteRole
from tracecat.auth.types import Role
from tracecat.authz.scopes import ADMIN_SCOPES
from tracecat.db.engine import get_async_session
from tracecat.db.models import TableColumn, Workspace
from tracecat.tables.enums import SqlType
from tracecat.tables.router import router as tables_router
from tracecat.tables.schema_events import changed
from tracecat.tables.schemas import (
    TableColumnCreate,
    TableColumnUpdate,
    TableCreate,
    TableRowInsert,
    TableUpdate,
)
from tracecat.tables.service import TablesService

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("db")]


@pytest.fixture
def alice_role(svc_workspace: Workspace) -> Role:
    return Role(
        type="user",
        user_id=uuid.uuid4(),
        workspace_id=svc_workspace.id,
        organization_id=svc_workspace.organization_id,
        service_id="tracecat-api",
        scopes=ADMIN_SCOPES,
    )


@pytest.fixture
async def api(
    session: AsyncSession, alice_role: Role
) -> AsyncIterator[httpx.AsyncClient]:
    app = FastAPI()
    app.include_router(tables_router)
    role_dependency = get_args(WorkspaceActorRouteRole)[1].dependency
    app.dependency_overrides[role_dependency] = lambda: alice_role
    app.dependency_overrides[get_async_session] = lambda: session
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://api") as client:
        yield client


async def test_table_schema_changes_record_events(
    session: AsyncSession, alice_role: Role, api: httpx.AsyncClient
) -> None:
    tables = TablesService(session, role=alice_role)
    table = await tables.create_table(
        TableCreate(
            name="alerts",
            columns=[
                TableColumnCreate(name="ip", type=SqlType.TEXT, is_index=True),
                TableColumnCreate(name="score", type=SqlType.INTEGER, default=0),
            ],
        )
    )
    table_id = table.id
    await tables.insert_row(table, TableRowInsert(data={"ip": "10.0.0.1"}))
    await tables.update_table(table, TableUpdate(name="alerts_v2"))

    note = await tables.create_column(
        table, TableColumnCreate(name="note", type=SqlType.TEXT)
    )
    await tables.update_column(note, TableColumnUpdate(name="comment"))
    await tables.update_column(
        note, TableColumnUpdate(type=SqlType.SELECT, options=["benign", "malicious"])
    )
    await tables.update_column(note, TableColumnUpdate(default="benign"))

    table = await tables.get_table(table_id)
    ip, score = sorted(
        (c for c in table.columns if c.name in {"ip", "score"}), key=lambda c: c.name
    )
    await tables.update_column(ip, TableColumnUpdate(is_index=False))
    # Workspace sync and managed rollouts index columns directly.
    table = await tables.get_table(table_id)
    await tables.create_unique_index(table, "comment")
    await session.commit()
    await tables.delete_column(score)

    # An MCP client signed in as Alice deletes the table.
    mcp = TablesService(
        session, role=alice_role.model_copy(update={"service_id": "tracecat-mcp"})
    )
    await mcp.delete_table(await mcp.get_table(table_id))

    # The history outlives the table, and pages newest first.
    events: list[dict[str, Any]] = []
    params: dict[str, str | int] = {"limit": 4}
    while True:
        response = await api.get(f"/tables/{table_id}/schema-events", params=params)
        assert response.status_code == 200, response.text
        body = response.json()
        events.extend(body["items"])
        if not body["has_more"]:
            break
        params = {"limit": 4, "cursor": body["next_cursor"]}
    events.reverse()

    # One event per change: renames, type changes and unique indexes are
    # column or table updates. An index records its own event, after the
    # table or column it is created with.
    assert [(e["type"], e["data"].get("column_name")) for e in events] == [
        ("table_created", None),
        ("column_updated", "ip"),
        ("table_updated", None),
        ("column_created", None),
        ("column_updated", "comment"),
        ("column_updated", "comment"),
        ("column_updated", "comment"),
        ("column_updated", "ip"),
        ("column_updated", "comment"),
        ("column_deleted", None),
        ("table_deleted", None),
    ]
    data = [e["data"] for e in events]
    created, ip_indexed, renamed, column_created = data[:4]
    assert created["name"] == "alerts"
    assert [
        (c["name"], c["type"], c["default"], c["is_index"]) for c in created["columns"]
    ] == [("ip", "TEXT", None, False), ("score", "INTEGER", "0", False)]
    assert ip_indexed["column_id"] == str(
        next(c.id for c in table.columns if c.name == "ip")
    )
    assert (ip_indexed["old"], ip_indexed["new"]) == (
        {"is_index": False},
        {"is_index": True},
    )
    assert renamed == {"old": {"name": "alerts"}, "new": {"name": "alerts_v2"}}
    assert column_created["column"]["name"] == "note"
    assert column_created["column"]["id"] == str(note.id)

    column_renamed, retyped, default_changed = data[4:7]
    assert column_renamed["column_id"] == str(note.id)
    assert (column_renamed["old"], column_renamed["new"]) == (
        {"name": "note"},
        {"name": "comment"},
    )
    # Settings that did not change are left out.
    assert (retyped["old"], retyped["new"]) == (
        {"type": "TEXT", "options": None},
        {"type": "SELECT", "options": ["benign", "malicious"]},
    )
    assert (default_changed["old"], default_changed["new"]) == (
        {"default": None},
        {"default": "benign"},
    )

    unindexed, indexed = data[7], data[8]
    assert (unindexed["old"], unindexed["new"]) == (
        {"is_index": True},
        {"is_index": False},
    )
    assert indexed["column_id"] == str(note.id)
    assert (indexed["old"], indexed["new"]) == (
        {"is_index": False},
        {"is_index": True},
    )

    # A dropped column keeps its definition; a deleted table its final schema.
    # Neither keeps values.
    assert data[9] == {
        "column": {
            "id": str(score.id),
            "name": "score",
            "type": "INTEGER",
            "nullable": True,
            "default": "0",
            "is_index": False,
            "options": None,
        }
    }
    deleted = data[10]
    assert deleted["name"] == "alerts_v2"
    assert sorted(
        (c["name"], c["type"], c["is_index"]) for c in deleted["columns"]
    ) == [("comment", "SELECT", True), ("ip", "TEXT", False)]
    assert "10.0.0.1" not in str(data)

    alice = {"actor_type": "user", "actor_id": str(alice_role.user_id)}
    for event in events[:-1]:
        assert {k: event["actor"].get(k) for k in alice} == alice
    assert events[-1]["actor"]["actor_type"] == "agent"
    assert events[-1]["actor"]["via"] == "mcp"
    assert events[-1]["actor"]["on_behalf_of_user_id"] == str(alice_role.user_id)


async def test_changed_compares_settings_as_json() -> None:
    """1 → true is a change, at any depth; 1 → 1.0 and an enum → its value are not."""
    change = changed({"default": 1}, {"default": True})
    assert change is not None and change.new == {"default": True}
    assert changed({"default": {"a": [1]}}, {"default": {"a": [True]}}) is not None
    # Numbers compare by value, as JSONB does.
    assert changed({"default": 1}, {"default": 1.0}) is None
    assert changed({"default": {"a": [1]}}, {"default": {"a": [1]}}) is None
    assert changed({"type": "TEXT"}, {"type": SqlType.TEXT}) is None


async def test_json_default_type_change_is_saved(
    session: AsyncSession, alice_role: Role
) -> None:
    """A default changed from 1 to true is saved, as its event records."""
    tables = TablesService(session, role=alice_role)
    table = await tables.create_table(
        TableCreate(
            name=f"flags_{uuid.uuid4().hex[:8]}",
            columns=[
                TableColumnCreate(
                    name="config", type=SqlType.JSONB, default={"flag": 1}
                )
            ],
        )
    )
    column = table.columns[0]
    await tables.update_column(column, TableColumnUpdate(default={"flag": True}))
    saved = await session.scalar(
        sa.select(sa.cast(TableColumn.default, sa.Text)).where(
            TableColumn.id == column.id
        )
    )
    assert saved == '{"flag": true}'
