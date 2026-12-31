"""End to end: export overrides as dataset records, and rebuild cases and rows at a moment.

Drives the real cases and tables services against Postgres as an agent, a
workflow, an MCP client and a person, then reads back through the routes:
``GET /overrides/export`` (NDJSON), ``GET /cases/{id}/state`` and
``GET /tables/{id}/rows/{row_id}/state``.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from tests.shared import add_workspace_member
from tests.unit.change_actors import (
    as_agent,
    create_agent_session,
    create_user,
    user_role,
    via_workflow,
)
from tracecat import service as service_module
from tracecat.auth.types import Role
from tracecat.cases import router as cases_router
from tracecat.cases.dropdowns.schemas import (
    CaseDropdownDefinitionCreate,
    CaseDropdownOptionCreate,
    CaseDropdownValueInput,
)
from tracecat.cases.dropdowns.service import (
    CaseDropdownDefinitionsService,
    CaseDropdownValuesService,
)
from tracecat.cases.enums import CasePriority, CaseSeverity, CaseStatus
from tracecat.cases.event_schemas import CaseStateRead
from tracecat.cases.schemas import CaseCreate, CaseFieldCreate, CaseUpdate
from tracecat.cases.service import CaseFieldsService, CasesService
from tracecat.cases.tags.service import CaseTagsService
from tracecat.change_sets import overrides as overrides_module
from tracecat.change_sets import router as overrides_router
from tracecat.change_sets.enums import ChangeActorType, ChangeVia, OverrideKind
from tracecat.change_sets.schemas import OverrideRecord
from tracecat.change_sets.types import OverrideFilters
from tracecat.db.models import (
    AgentSession,
    CaseEventChange,
    Table,
    TableRowChange,
    User,
    Workspace,
)
from tracecat.tables import history_router
from tracecat.tables.enums import SqlType
from tracecat.tables.schemas import (
    TableColumnCreate,
    TableColumnUpdate,
    TableCreate,
    TableRowInsert,
    TableRowStateRead,
)
from tracecat.tables.service import TablesService
from tracecat.tags.schemas import TagUpdate

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("db")]


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """No MinIO needed."""
    yield


@pytest.fixture(autouse=True)
def page_sessions(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """Read each export page through the test's transaction."""

    @asynccontextmanager
    async def use_test_session() -> AsyncIterator[AsyncSession]:
        yield session

    monkeypatch.setattr(
        service_module, "get_async_session_context_manager", use_test_session
    )


@pytest.fixture
async def alice(session: AsyncSession) -> User:
    return await create_user(session, "alice")


@pytest.fixture
def role(svc_workspace: Workspace, alice: User) -> Role:
    return user_role(svc_workspace, alice)


@pytest.fixture
async def agent_session(
    session: AsyncSession, svc_workspace: Workspace
) -> AgentSession:
    """An agent session on version 1 of a "Triage" preset, from a workflow run."""
    return await create_agent_session(
        session, svc_workspace, source_wf_exec_id=f"wf_{'a' * 22}/exec_{'a' * 22}"
    )


_EARLIER = timedelta(microseconds=1)
"""Just before a line's time: the moment before it was written."""


async def _export(
    session: AsyncSession, role: Role, cursor: str | None = None, **filters: Any
) -> tuple[list[OverrideRecord], dict[str, Any] | None]:
    """Export through the route: the records, and the closing ``_export`` line if any."""
    response = await overrides_router.export_overrides(
        role=role,
        filters=overrides_router.override_filters(
            **{
                "case_id": None,
                "table_id": None,
                "row_id": None,
                "agent_preset_version_id": None,
                "since": None,
                "until": None,
                **filters,
            }
        ),
        cursor=cursor,
    )
    assert isinstance(response, StreamingResponse)
    assert response.media_type == "application/x-ndjson"
    body = b""
    async for chunk in response.body_iterator:
        assert isinstance(chunk, bytes)
        body += chunk
    assert body.endswith(b"\n") or not body
    lines = body.decode().splitlines()
    trailer = None
    if lines and lines[-1].startswith('{"_export"'):
        trailer = json.loads(lines.pop())["_export"]
    return [OverrideRecord.model_validate_json(line) for line in lines], trailer


async def _update_case(
    cases: CasesService, case_id: uuid.UUID, params: CaseUpdate
) -> None:
    case = await cases.get_case(case_id)
    assert case is not None
    await cases.update_case(case, params)


@pytest.fixture
async def table(session: AsyncSession, role: Role) -> Table:
    tables = TablesService(session=session, role=role)
    table = await tables.create_table(
        TableCreate(
            name=f"assets_{uuid.uuid4().hex[:6]}",
            columns=[
                TableColumnCreate(name="key", type=SqlType.TEXT, is_index=True),
                TableColumnCreate(name="severity", type=SqlType.TEXT),
                TableColumnCreate(name="score", type=SqlType.INTEGER),
            ],
        )
    )
    await session.commit()
    return table


async def test_export_overrides_as_ndjson_records(
    session: AsyncSession,
    role: Role,
    alice: User,
    svc_workspace: Workspace,
    agent_session: AgentSession,
    table: Table,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = CasesService(session=session, role=role)
    mcp_client = CasesService(
        session=session, role=role.model_copy(update={"service_id": "tracecat-mcp"})
    )
    tables = TablesService(session=session, role=role)

    # The agent creates a case at high severity and Alice lowers it.
    with as_agent(agent_session, tool_call_id="toolu_create"):
        case = await cases.create_case(
            CaseCreate(
                summary="Ransomware",
                description="EDR alert",
                status=CaseStatus.NEW,
                priority=CasePriority.LOW,
                severity=CaseSeverity.HIGH,
            )
        )
    case_id = case.id
    await _update_case(cases, case_id, CaseUpdate(severity=CaseSeverity.LOW))
    # A workflow running as Alice sets the priority; she overrides it.
    with via_workflow():
        await _update_case(cases, case_id, CaseUpdate(priority=CasePriority.HIGH))
    await _update_case(cases, case_id, CaseUpdate(priority=CasePriority.MEDIUM))
    # An MCP client (an agent with no session) sets the status; she overrides it.
    await _update_case(mcp_client, case_id, CaseUpdate(status=CaseStatus.IN_PROGRESS))
    await _update_case(cases, case_id, CaseUpdate(status=CaseStatus.ON_HOLD))

    # The agent inserts a row, then raises its severity; Alice overrides both.
    with as_agent(agent_session, tool_call_id="toolu_row"):
        row = await tables.insert_row(
            table, TableRowInsert(data={"key": "a", "severity": "low", "score": 1})
        )
        await session.commit()
        await tables.update_row(table, row["id"], {"severity": "high"})
        await session.commit()
    row_id = row["id"]
    await tables.update_row(table, row_id, {"score": 2, "severity": "medium"})
    await session.commit()

    records, trailer = await _export(session, role)
    assert trailer is None
    mine = [
        record
        for record in records
        if record.case_id == case_id or record.table_id == table.id
    ]
    assert [
        (
            record.kind,
            record.field_key,
            record.columns,
            record.before_value,
            record.agent_value,
            record.human_value,
        )
        for record in mine
    ] == [
        # Alice's row update overrode two agent lines; the latest, per
        # column, is the one recorded.
        (
            OverrideKind.TABLE_ROW,
            None,
            ["severity"],
            {"severity": "low"},
            {"severity": "high"},
            {"severity": "medium"},
        ),
        (OverrideKind.CASE, "status", None, "new", "in_progress", "on_hold"),
        (OverrideKind.CASE, "priority", None, "low", "high", "medium"),
        # A value the agent created the case with has no value before it.
        (OverrideKind.CASE, "severity", None, None, "high", "low"),
    ]
    by_key = {record.field_key or "row": record for record in mine}
    severity = by_key["severity"]
    assert severity.case_id == case_id
    assert severity.agent_actor_type == ChangeActorType.AGENT
    assert severity.agent_via is None
    assert severity.agent_session_id == agent_session.id
    assert severity.agent_preset_id == agent_session.agent_preset_id
    assert severity.agent_preset_version_id == agent_session.agent_preset_version_id
    assert severity.tool_call_id == "toolu_create"
    assert severity.wf_exec_id == agent_session.source_wf_exec_id
    assert severity.transcript_url == (
        f"/workspaces/{svc_workspace.id}/agents/{agent_session.agent_preset_id}"
        f"?tab=live-chat&session={agent_session.id}"
    )
    assert severity.human_user_id == alice.id
    assert severity.agent_changed_at < severity.human_changed_at
    row_record = by_key["row"]
    assert (row_record.table_id, row_record.row_id) == (table.id, row_id)
    assert row_record.tool_call_id == "toolu_row"
    assert row_record.transcript_url == severity.transcript_url
    # No session to link to for an MCP client or a workflow.
    status = by_key["status"]
    assert (status.agent_actor_type, status.agent_via) == (
        ChangeActorType.AGENT,
        ChangeVia.MCP,
    )
    assert (status.agent_session_id, status.transcript_url) == (None, None)
    priority = by_key["priority"]
    assert (priority.agent_actor_type, priority.agent_via) == (
        ChangeActorType.USER,
        ChangeVia.WORKFLOW,
    )
    assert priority.wf_exec_id is not None
    assert (
        priority.agent_preset_id,
        priority.agent_preset_version_id,
        priority.agent_session_id,
        priority.tool_call_id,
        priority.transcript_url,
    ) == (None, None, None, None, None)

    # Filters are the list's.
    by_table, _ = await _export(session, role, table_id=table.id)
    assert [record.override_id for record in by_table] == [row_record.override_id]
    by_version, _ = await _export(
        session,
        role,
        agent_preset_version_id=agent_session.agent_preset_version_id,
    )
    assert {record.override_id for record in by_version} == {
        row_record.override_id,
        severity.override_id,
    }
    with pytest.raises(HTTPException) as both:
        await _export(session, role, case_id=case_id, table_id=table.id)
    assert both.value.status_code == 400

    # The export reads one page at a time.
    monkeypatch.setattr(overrides_module, "_EXPORT_PAGE_SIZE", 1)
    paged, trailer = await _export(session, role, case_id=case_id)
    assert [record.field_key for record in paged] == [
        "status",
        "priority",
        "severity",
    ]
    assert trailer is None

    # Cut off at its cap, it ends with the cursor to resume from.
    capped = [
        item
        async for item in overrides_module.export_override_records(
            role, OverrideFilters(case_id=case_id), max_records=2
        )
    ]
    assert [item.field_key for item in capped if isinstance(item, OverrideRecord)] == [
        "status",
        "priority",
    ]
    cut_off = capped[-1]
    assert isinstance(cut_off, overrides_module.OverrideExportCutOff)
    rest, trailer = await _export(
        session, role, cursor=cut_off.next_cursor, case_id=case_id
    )
    assert [record.field_key for record in rest] == ["severity"]
    assert trailer is None
    # A cursor from other filters is a bad request, not a stream.
    with pytest.raises(HTTPException) as mismatch:
        await _export(session, role, cursor=cut_off.next_cursor, table_id=table.id)
    assert mismatch.value.status_code == 400

    # A page that fails after the first ends the stream with the cursor to
    # resume from.
    read_page = overrides_module.OverridesService._records
    calls = 0

    async def fail_second_page(
        self: overrides_module.OverridesService, *args: Any, **kwargs: Any
    ) -> tuple[list[OverrideRecord], str | None]:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("connection lost")
        return await read_page(self, *args, **kwargs)

    monkeypatch.setattr(overrides_module.OverridesService, "_records", fail_second_page)
    first, trailer = await _export(session, role, case_id=case_id)
    assert [record.field_key for record in first] == ["status"]
    assert trailer is not None and trailer["complete"] is False
    resumed, trailer = await _export(
        session, role, cursor=trailer["next_cursor"], case_id=case_id
    )
    assert [record.field_key for record in resumed] == ["priority", "severity"]
    assert trailer is None


async def _case_state(
    session: AsyncSession, role: Role, case_id: uuid.UUID, at: datetime | None
) -> CaseStateRead:
    return await cases_router.get_case_state(
        role=role, session=session, case_id=case_id, at=at
    )


async def _live_case(cases: CasesService, case_id: uuid.UUID) -> dict[str, Any]:
    """The live case in the shape of a rebuilt state."""
    case = await cases.get_case(case_id)
    assert case is not None
    snapshot = (await cases._snapshots([case]))[case_id]
    return snapshot.model_dump(mode="json")


async def _case_line_at(session: AsyncSession, case_id: uuid.UUID) -> datetime:
    """When the case's latest change line was written."""
    at = await session.scalar(
        sa.select(sa.func.max(CaseEventChange.created_at)).where(
            CaseEventChange.case_id == case_id
        )
    )
    assert isinstance(at, datetime)
    return at


async def test_case_state_at_a_moment(
    session: AsyncSession, role: Role, alice: User, agent_session: AgentSession
) -> None:
    assert role.organization_id and role.workspace_id
    await add_workspace_member(
        session,
        organization_id=role.organization_id,
        workspace_id=role.workspace_id,
        user_id=alice.id,
    )
    fields = CaseFieldsService(session=session, role=role)
    await fields.create_field(CaseFieldCreate(name="hostname", type=SqlType.TEXT))
    await fields.create_field(CaseFieldCreate(name="hits", type=SqlType.INTEGER))
    definitions = CaseDropdownDefinitionsService(session=session, role=role)
    source = await definitions.create_definition(
        CaseDropdownDefinitionCreate(
            name="Source", ref="source", is_ordered=False, options=[]
        )
    )
    await definitions.add_option(
        source.id, CaseDropdownOptionCreate(label="Email", ref="email")
    )
    await definitions.add_option(
        source.id, CaseDropdownOptionCreate(label="EDR", ref="edr")
    )
    cases = CasesService(session=session, role=role)
    tags = CaseTagsService(session=session, role=role)
    dropdowns = CaseDropdownValuesService(session=session, role=role)

    with as_agent(agent_session):
        case = await cases.create_case(
            CaseCreate(
                summary="Phishing",
                description="First draft",
                status=CaseStatus.NEW,
                priority=CasePriority.LOW,
                severity=CaseSeverity.LOW,
                payload={"ips": ["10.0.0.1"]},
                fields={"hostname": "web-1"},
                dropdown_values=[
                    CaseDropdownValueInput(definition_ref="source", option_ref="email")
                ],
            ),
            tags=["triage"],
            create_missing_tags=True,
        )
    case_id = case.id
    created_at = await session.scalar(
        sa.select(CaseEventChange.created_at).where(
            CaseEventChange.case_id == case_id, CaseEventChange.field_key == "case"
        )
    )
    assert isinstance(created_at, datetime)
    await _update_case(
        cases,
        case_id,
        CaseUpdate(
            status=CaseStatus.IN_PROGRESS,
            description="Second draft",
            payload={"ips": ["10.0.0.1", "10.0.0.2"]},
            fields={"hits": 3},
        ),
    )
    await tags.add_case_tag(case_id, "phish", create_if_missing=True)
    middle_case = await _live_case(cases, case_id)
    middle = await _case_line_at(session, case_id)

    await _update_case(
        cases,
        case_id,
        CaseUpdate(
            severity=CaseSeverity.HIGH,
            assignee_id=alice.id,
            summary="Credential phishing",
            fields={"hostname": "web-2", "hits": None},
        ),
    )
    # Renaming a tag records no case change; removing it is still matched by ID.
    triage = await tags.get_tag_by_ref("triage")
    await tags.update_tag(triage, TagUpdate(name="Triaged"))
    await tags.remove_case_tag(case_id, "triaged")
    await dropdowns.set_value_from_input(
        case_id, CaseDropdownValueInput(definition_ref="source", option_ref="edr")
    )
    await _update_case(
        cases,
        case_id,
        CaseUpdate(description="Final", payload={"ips": [], "user": "bob"}),
    )
    live_case = await _live_case(cases, case_id)

    # Now, the rebuilt case is the live case.
    now = await _case_state(session, role, case_id, None)
    assert not now.deleted
    assert now.case.model_dump(mode="json") == live_case
    assert now.created_at == created_at and now.deleted_at is None
    assert len(now.applied_change_ids) == len(set(now.applied_change_ids)) > 1
    # Earlier, it is the case as it was then, with the refs of the time.
    then = await _case_state(session, role, case_id, middle)
    assert then.as_of == middle
    assert then.case.model_dump(mode="json") == middle_case
    assert [tag.ref for tag in then.case.tags] == ["phish", "triage"]
    assert triage.id in {tag.id for tag in then.case.tags}
    assert then.case.fields == {"hostname": "web-1", "hits": 3}
    assert then.case.dropdowns[str(source.id)].ref == "source"
    # Lines apply in order, so an earlier state uses a prefix of them.
    assert (
        then.applied_change_ids
        == now.applied_change_ids[: len(then.applied_change_ids)]
    )

    # Before it was created, it did not exist.
    with pytest.raises(HTTPException) as early:
        await _case_state(session, role, case_id, created_at - _EARLIER)
    assert early.value.status_code == 404

    # A deleted case reads as deleted from then on, and as it was before.
    live = await cases.get_case(case_id)
    assert live is not None
    await cases.delete_case(live)
    gone = await _case_state(session, role, case_id, None)
    assert gone.deleted and gone.deleted_at is not None
    assert gone.case.model_dump(mode="json") == live_case
    assert gone.created_at == now.created_at
    assert (await _case_state(session, role, case_id, middle)).case == then.case
    with pytest.raises(HTTPException) as unknown:
        await _case_state(session, role, uuid.uuid4(), None)
    assert unknown.value.status_code == 404

    # A case with no creation snapshot (created before lines were recorded)
    # can't be rebuilt.
    old = await cases.create_case(
        CaseCreate(
            summary="Old",
            description="Before history",
            status=CaseStatus.NEW,
            priority=CasePriority.LOW,
            severity=CaseSeverity.LOW,
        )
    )
    await session.execute(
        sa.delete(CaseEventChange).where(CaseEventChange.case_id == old.id)
    )
    await session.commit()
    with pytest.raises(HTTPException) as legacy:
        await _case_state(session, role, old.id, None)
    assert legacy.value.status_code == 409


async def test_case_state_ignores_legacy_type_pin(
    session: AsyncSession, role: Role
) -> None:
    cases = CasesService(session=session, role=role)
    case = await cases.create_case(
        CaseCreate(
            summary="Legacy case",
            description="Historical pin",
            status=CaseStatus.NEW,
            priority=CasePriority.LOW,
            severity=CaseSeverity.LOW,
        )
    )
    case_id = case.id
    pin = uuid.uuid4()

    snapshots = sa.select(CaseEventChange).where(
        CaseEventChange.case_id == case_id, CaseEventChange.field_key == "case"
    )
    created = (await session.scalars(snapshots)).one()
    created.new_value = {**created.new_value, "case_type_version_id": str(pin)}
    await session.commit()
    live = await _case_state(session, role, case_id, None)
    assert not live.deleted
    assert "case_type_version_id" not in live.case.model_dump()
    assert live.case.summary == "Legacy case"

    await cases.delete_case(case)
    deleted = (
        await session.scalars(snapshots.where(CaseEventChange.new_value.is_(None)))
    ).one()
    deleted.old_value = {**deleted.old_value, "case_type_version_id": str(pin)}
    await session.commit()
    gone = await _case_state(session, role, case_id, None)
    assert gone.deleted
    assert "case_type_version_id" not in gone.case.model_dump()
    assert gone.case.summary == "Legacy case"


async def _row_state(
    session: AsyncSession,
    role: Role,
    table: Table,
    row_id: uuid.UUID,
    at: datetime | None,
) -> TableRowStateRead:
    return await history_router.get_row_state(
        role=role, session=session, table_id=table.id, row_id=row_id, at=at
    )


async def _row_line_at(session: AsyncSession, row_id: uuid.UUID) -> datetime:
    """When the row's latest history line was written."""
    at = await session.scalar(
        sa.select(sa.func.max(TableRowChange.created_at)).where(
            TableRowChange.row_id == row_id
        )
    )
    assert isinstance(at, datetime)
    return at


async def test_table_row_state_at_a_moment(
    session: AsyncSession, role: Role, agent_session: AgentSession, table: Table
) -> None:
    tables = TablesService(session=session, role=role)
    user_columns = ("key", "severity", "score")

    async def live(row_id: uuid.UUID) -> dict[str, Any]:
        row = await tables.get_row(table, row_id)
        return {name: row[name] for name in user_columns}

    async def update(row_id: uuid.UUID, values: dict[str, Any]) -> None:
        await tables.update_row(table, row_id, values)
        await session.commit()

    with as_agent(agent_session):
        row = await tables.insert_row(
            table, TableRowInsert(data={"key": "a", "severity": "low", "score": 1})
        )
        await session.commit()
    row_id = row["id"]
    inserted_at = await _row_line_at(session, row_id)
    await update(row_id, {"score": 2})
    await update(row_id, {"severity": "high", "score": 3})
    middle_row = await live(row_id)
    middle = await _row_line_at(session, row_id)
    await update(row_id, {"severity": None})
    await update(row_id, {"key": "b"})
    live_row = await live(row_id)
    last_at = await _row_line_at(session, row_id)

    now = await _row_state(session, role, table, row_id, None)
    assert not now.deleted
    assert {name: now.row[name] for name in user_columns} == live_row
    assert now.row["id"] == str(row_id)
    assert len(now.applied_change_ids) == 5
    # updated_at is the time of the last line applied.
    assert datetime.fromisoformat(now.row["updated_at"]) == last_at
    then = await _row_state(session, role, table, row_id, middle)
    assert {name: then.row[name] for name in user_columns} == middle_row
    assert then.applied_change_ids == now.applied_change_ids[:3]
    assert datetime.fromisoformat(then.row["updated_at"]) == middle
    at_insert = await _row_state(session, role, table, row_id, inserted_at)
    assert datetime.fromisoformat(at_insert.row["updated_at"]) == inserted_at
    with pytest.raises(HTTPException) as early:
        await _row_state(session, role, table, row_id, inserted_at - _EARLIER)
    assert early.value.status_code == 404

    # After a delete, the row reads as deleted with its last values.
    await tables.delete_row(table, row_id)
    await session.commit()
    gone = await _row_state(session, role, table, row_id, None)
    assert gone.deleted and gone.deleted_at is not None
    assert {name: gone.row[name] for name in user_columns} == live_row
    assert gone.applied_change_ids[:5] == now.applied_change_ids
    assert (await _row_state(session, role, table, row_id, middle)).row == then.row
    with pytest.raises(HTTPException) as unknown:
        await _row_state(session, role, table, uuid.uuid4(), None)
    assert unknown.value.status_code == 404

    # Without its insert line (retention dropped it, or it predates
    # history), a row can't be rebuilt.
    other = await tables.insert_row(table, TableRowInsert(data={"key": "c"}))
    await session.commit()
    await update(other["id"], {"score": 7})
    await session.execute(
        sa.delete(TableRowChange).where(
            TableRowChange.row_id == other["id"],
            TableRowChange.operation == "insert",
        )
    )
    await session.commit()
    with pytest.raises(HTTPException) as dropped:
        await _row_state(session, role, table, other["id"], None)
    assert dropped.value.status_code == 409

    # Nor across a column rename after its insert, which row history doesn't
    # record. Before the rename it still can, and so can a row deleted before.
    kept = await tables.insert_row(table, TableRowInsert(data={"key": "d"}))
    await session.commit()
    kept_at = await _row_line_at(session, kept["id"])
    loaded = await tables.get_table(table.id)
    score = next(column for column in loaded.columns if column.name == "score")
    await tables.update_column(score, TableColumnUpdate(name="points"))
    await session.commit()
    with pytest.raises(HTTPException) as renamed:
        await _row_state(session, role, table, kept["id"], None)
    assert renamed.value.status_code == 409
    assert (await _row_state(session, role, table, kept["id"], kept_at)).row[
        "key"
    ] == "d"
    assert (await _row_state(session, role, table, row_id, None)).deleted


async def test_table_row_state_stubs_cells_too_deep_to_serialize(
    session: AsyncSession, role: Role
) -> None:
    """A rebuilt row serves a deeply nested JSONB cell as a stub."""
    tables = TablesService(session=session, role=role)
    table = await tables.create_table(
        TableCreate(
            name=f"deep_{uuid.uuid4().hex[:8]}",
            columns=[
                TableColumnCreate(name="key", type=SqlType.TEXT),
                TableColumnCreate(name="detail", type=SqlType.JSONB),
            ],
        )
    )
    await session.commit()
    deep: Any = 1
    for _ in range(260):
        deep = {"a": deep}
    row = await tables.insert_row(
        table, TableRowInsert(data={"key": "a", "detail": deep})
    )
    await session.commit()

    state = await _row_state(session, role, table, row["id"], None)
    dumped = state.model_dump(mode="json")
    stub = dumped["row"]["detail"]
    assert set(stub) == {"truncated", "sha256", "bytes"}
    assert stub["truncated"] is True
    assert len(stub["sha256"]) == 64
    int(stub["sha256"], 16)
    assert isinstance(stub["bytes"], int) and stub["bytes"] > 0
    assert dumped["row"]["key"] == "a"
