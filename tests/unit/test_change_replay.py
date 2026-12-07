"""End to end: export overrides as dataset records, and rebuild cases and rows at a moment.

Drives the real cases and tables services against Postgres as an agent, a
workflow, an MCP client and a person, then reads back through the routes:
``GET /overrides/export`` (NDJSON), ``GET /cases/{id}/state`` and
``GET /tables/{id}/rows/{row_id}/state``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.schemas import UserRole
from tracecat.auth.types import Role
from tracecat.authz.scopes import ADMIN_SCOPES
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
from tracecat.contexts import (
    ExecutorProvenance,
    ctx_agent_session_id,
    ctx_executor_provenance,
)
from tracecat.db.models import (
    AgentPreset,
    AgentPresetVersion,
    AgentSession,
    CaseEventChange,
    Table,
    TableRowChange,
    User,
    Workspace,
)
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.tables import history_router
from tracecat.tables.enums import SqlType
from tracecat.tables.schemas import (
    TableColumnCreate,
    TableCreate,
    TableRowInsert,
    TableRowStateRead,
)
from tracecat.tables.service import TablesService

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("db")]


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """No MinIO needed."""
    yield


@pytest.fixture(autouse=True)
def no_after_commit_work() -> Iterator[None]:
    """Skip duration syncs: they run in their own sessions."""
    with patch(
        "tracecat.cases.events.sync_case_duration", new=AsyncMock(return_value=True)
    ):
        yield


@pytest.fixture
async def alice(session: AsyncSession) -> User:
    user = User(
        id=uuid.uuid4(),
        email=f"alice-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="hashed",
        role=UserRole.BASIC,
        is_active=True,
        is_superuser=False,
        is_verified=True,
    )
    session.add(user)
    await session.commit()
    return user


@pytest.fixture
def role(svc_workspace: Workspace, alice: User) -> Role:
    return Role(
        type="user",
        workspace_id=svc_workspace.id,
        organization_id=svc_workspace.organization_id,
        user_id=alice.id,
        service_id="tracecat-api",
        scopes=ADMIN_SCOPES,
    )


@pytest.fixture
async def agent_session(
    session: AsyncSession, svc_workspace: Workspace
) -> AsyncIterator[AgentSession]:
    """An agent session on version 1 of a "Triage" preset, from a workflow run."""
    preset = AgentPreset(
        workspace_id=svc_workspace.id,
        name="Triage",
        slug=f"triage-{uuid.uuid4().hex[:8]}",
        model_name="claude-sonnet-4-5",
        model_provider="anthropic",
    )
    session.add(preset)
    await session.flush()
    version = AgentPresetVersion(
        workspace_id=svc_workspace.id,
        preset_id=preset.id,
        version=1,
        model_name="claude-sonnet-4-5",
        model_provider="anthropic",
    )
    session.add(version)
    await session.flush()
    agent = AgentSession(
        id=uuid.uuid4(),
        workspace_id=svc_workspace.id,
        title="Triage session",
        entity_type="workflow",
        entity_id=uuid.uuid4(),
        agent_preset_id=preset.id,
        agent_preset_version_id=version.id,
        source_wf_exec_id=f"wf_{'a' * 22}/exec_{'a' * 22}",
    )
    session.add(agent)
    await session.commit()
    yield agent


@contextmanager
def as_agent(agent: AgentSession, tool_call_id: str = "toolu_1") -> Iterator[None]:
    """Run as one of the agent's tool calls."""
    workflow = WorkflowUUID.new(uuid.uuid4())
    session_token = ctx_agent_session_id.set(agent.id)
    provenance_token = ctx_executor_provenance.set(
        ExecutorProvenance(
            wf_id=str(workflow),
            wf_exec_id=f"{workflow.short()}/exec_{'t' * 22}",
            service_account_id=None,
            tool_call_id=tool_call_id,
        )
    )
    try:
        yield
    finally:
        ctx_executor_provenance.reset(provenance_token)
        ctx_agent_session_id.reset(session_token)


@contextmanager
def via_workflow() -> Iterator[None]:
    """Run as a workflow action (acting as the role's user)."""
    workflow = WorkflowUUID.new(uuid.uuid4())
    token = ctx_executor_provenance.set(
        ExecutorProvenance(
            wf_id=str(workflow),
            wf_exec_id=f"{workflow.short()}/exec_{'w' * 22}",
            service_account_id=None,
            tool_call_id=None,
        )
    )
    try:
        yield
    finally:
        ctx_executor_provenance.reset(token)


async def _now(session: AsyncSession) -> datetime:
    """The database's clock, which line timestamps come from."""
    now = await session.scalar(sa.select(sa.func.clock_timestamp()))
    assert isinstance(now, datetime)
    return now


async def _export(
    session: AsyncSession, role: Role, **filters: Any
) -> list[OverrideRecord]:
    params: dict[str, Any] = {
        "case_id": None,
        "table_id": None,
        "row_id": None,
        "agent_preset_version_id": None,
        "since": None,
        "until": None,
        **filters,
    }
    response = await overrides_router.export_overrides(
        role=role, session=session, **params
    )
    assert isinstance(response, StreamingResponse)
    assert response.media_type == "application/x-ndjson"
    body = b""
    async for chunk in response.body_iterator:
        assert isinstance(chunk, bytes)
        body += chunk
    lines = body.decode().splitlines()
    assert body.endswith(b"\n") or not body
    return [OverrideRecord.model_validate_json(line) for line in lines]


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

    records = await _export(session, role)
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
    assert (priority.agent_session_id, priority.transcript_url) == (None, None)

    # Filters are the list's.
    by_table = await _export(session, role, table_id=table.id)
    assert [record.override_id for record in by_table] == [row_record.override_id]
    by_version = await _export(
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

    # The stream reads one page at a time, and stops at the cap.
    monkeypatch.setattr(overrides_router, "EXPORT_PAGE_SIZE", 1)
    monkeypatch.setattr(overrides_module, "EXPORT_PAGE_SIZE", 1)
    paged = await _export(session, role, case_id=case_id)
    assert [record.field_key for record in paged] == [
        "status",
        "priority",
        "severity",
    ]
    monkeypatch.setattr(overrides_module, "EXPORT_MAX_RECORDS", 2)
    capped = await _export(session, role, case_id=case_id)
    assert [record.field_key for record in capped] == ["status", "priority"]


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


async def test_case_state_at_a_moment(
    session: AsyncSession, role: Role, alice: User, agent_session: AgentSession
) -> None:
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

    before_creation = await _now(session)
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
    middle = await _now(session)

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
    await tags.remove_case_tag(case_id, "triage")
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
    assert now.created_at is not None and now.deleted_at is None
    assert len(now.applied_change_ids) == len(set(now.applied_change_ids)) > 1
    # Earlier, it is the case as it was then.
    then = await _case_state(session, role, case_id, middle)
    assert then.as_of == middle
    assert then.case.model_dump(mode="json") == middle_case
    assert then.case.tags == ["phish", "triage"]
    assert then.case.fields == {"hostname": "web-1", "hits": 3}

    # Before it was created, it did not exist.
    with pytest.raises(HTTPException) as early:
        await _case_state(session, role, case_id, before_creation)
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

    before_insert = await _now(session)
    with as_agent(agent_session):
        row = await tables.insert_row(
            table, TableRowInsert(data={"key": "a", "severity": "low", "score": 1})
        )
        await session.commit()
    row_id = row["id"]
    await update(row_id, {"score": 2})
    await update(row_id, {"severity": "high", "score": 3})
    middle_row = await live(row_id)
    middle = await _now(session)
    await update(row_id, {"severity": None})
    await update(row_id, {"key": "b"})
    live_row = await live(row_id)

    now = await _row_state(session, role, table, row_id, None)
    assert not now.deleted
    assert {name: now.row[name] for name in user_columns} == live_row
    assert now.row["id"] == str(row_id)
    assert len(now.applied_change_ids) == 5
    then = await _row_state(session, role, table, row_id, middle)
    assert {name: then.row[name] for name in user_columns} == middle_row
    assert then.applied_change_ids == now.applied_change_ids[:3]
    with pytest.raises(HTTPException) as early:
        await _row_state(session, role, table, row_id, before_insert)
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
