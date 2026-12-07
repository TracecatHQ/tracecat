"""End to end: export overrides as dataset records.

Drives the real cases and tables services against Postgres as an agent, a
workflow, an MCP client and a person, then reads back through
``GET /overrides/export`` (NDJSON).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.schemas import UserRole
from tracecat.auth.types import Role
from tracecat.authz.scopes import ADMIN_SCOPES
from tracecat.cases.enums import CasePriority, CaseSeverity, CaseStatus
from tracecat.cases.schemas import CaseCreate, CaseUpdate
from tracecat.cases.service import CasesService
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
    Table,
    User,
    Workspace,
)
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.tables.enums import SqlType
from tracecat.tables.schemas import (
    TableColumnCreate,
    TableCreate,
    TableRowInsert,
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
