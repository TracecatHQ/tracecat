"""End to end: a person's direct change to an agent's or a workflow's value is an override.

Drives the real cases and tables services against Postgres as an agent, a
workflow, an MCP client and a person, then reads the overrides back through
the ``GET /overrides`` route, the case feed and a row's history.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.schemas import UserRole
from tracecat.auth.types import Role
from tracecat.authz.scopes import ADMIN_SCOPES
from tracecat.cases.enums import CasePriority, CaseSeverity, CaseStatus
from tracecat.cases.schemas import CaseCreate, CaseFieldCreate, CaseUpdate
from tracecat.cases.service import CaseFieldsService, CasesService
from tracecat.change_sets import router as overrides_router
from tracecat.change_sets.enums import ChangeActorType, ChangeVia, OverrideKind
from tracecat.change_sets.schemas import OverrideListRead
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
from tracecat.exceptions import ScopeDeniedError
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.tables import history_router
from tracecat.tables.enums import SqlType
from tracecat.tables.schemas import TableColumnCreate, TableCreate, TableRowInsert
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
    """An agent session on version 1 of a "Triage" preset."""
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
    )
    session.add(agent)
    await session.commit()
    yield agent


@contextmanager
def as_agent(agent: AgentSession) -> Iterator[None]:
    """Run as the agent's tool call."""
    token = ctx_agent_session_id.set(agent.id)
    try:
        yield
    finally:
        ctx_agent_session_id.reset(token)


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


async def _overrides(
    session: AsyncSession,
    role: Role,
    *,
    case_id: uuid.UUID | None = None,
    table_id: uuid.UUID | None = None,
    row_id: uuid.UUID | None = None,
    agent_preset_version_id: uuid.UUID | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> OverrideListRead:
    return await overrides_router.list_overrides(
        role=role,
        session=session,
        case_id=case_id,
        table_id=table_id,
        row_id=row_id,
        agent_preset_version_id=agent_preset_version_id,
        since=since,
        until=until,
        limit=100,
        cursor=None,
    )


async def _update_case(
    cases: CasesService, case_id: uuid.UUID, params: CaseUpdate
) -> None:
    case = await cases.get_case(case_id)
    assert case is not None
    await cases.update_case(case, params)


async def test_case_overrides(
    session: AsyncSession, role: Role, alice: User, agent_session: AgentSession
) -> None:
    cases = CasesService(session=session, role=role)
    mcp_client = CasesService(
        session=session, role=role.model_copy(update={"service_id": "tracecat-mcp"})
    )
    case = await cases.create_case(
        CaseCreate(
            summary="Suspicious login",
            description="Impossible travel",
            status=CaseStatus.NEW,
            priority=CasePriority.LOW,
            severity=CaseSeverity.LOW,
        )
    )
    case_id = case.id

    # An agent's severity, which Alice overrides and then changes again.
    with as_agent(agent_session):
        await _update_case(cases, case_id, CaseUpdate(severity=CaseSeverity.HIGH))
    await _update_case(cases, case_id, CaseUpdate(severity=CaseSeverity.LOW))
    await _update_case(cases, case_id, CaseUpdate(severity=CaseSeverity.MEDIUM))
    # A workflow running as Alice sets the priority; Alice herself overrides it.
    with via_workflow():
        await _update_case(cases, case_id, CaseUpdate(priority=CasePriority.HIGH))
    await _update_case(cases, case_id, CaseUpdate(priority=CasePriority.MEDIUM))
    # An MCP client signed in as Alice is an agent too.
    await _update_case(mcp_client, case_id, CaseUpdate(status=CaseStatus.IN_PROGRESS))
    await _update_case(cases, case_id, CaseUpdate(status=CaseStatus.ON_HOLD))

    page = await _overrides(session, role, case_id=case_id)
    # Alice changing her own value is not an override.
    assert [
        (item.kind, item.field_key, item.old, item.new, item.overridden.value)
        for item in page.items
    ] == [
        (OverrideKind.CASE, "status", "in_progress", "on_hold", "in_progress"),
        (OverrideKind.CASE, "priority", "high", "medium", "high"),
        (OverrideKind.CASE, "severity", "high", "low", "high"),
    ]
    assert all(item.case_id == case_id for item in page.items)
    overridden = [item.overridden.actor for item in page.items]
    assert [
        (actor.actor_type, actor.via) for actor in overridden if actor is not None
    ] == [
        (ChangeActorType.AGENT, ChangeVia.MCP),
        (ChangeActorType.USER, ChangeVia.WORKFLOW),
        (ChangeActorType.AGENT, None),
    ]
    agent_actor = overridden[2]
    assert agent_actor is not None
    assert agent_actor.actor_id == agent_session.id
    assert agent_actor.actor_name == "Triage"
    for item in page.items:
        assert item.actor is not None
        assert (item.actor.actor_type, item.actor.actor_id, item.actor.via) == (
            ChangeActorType.USER,
            alice.id,
            None,
        )
        assert item.overridden.created_at <= item.created_at
    assert [user.id for user in page.users] == [alice.id]

    # Filters: the agent's preset version, and the time of Alice's change.
    by_version = await _overrides(
        session,
        role,
        agent_preset_version_id=agent_session.agent_preset_version_id,
    )
    assert [item.field_key for item in by_version.items] == ["severity"]
    middle = page.items[1].created_at
    since = await _overrides(session, role, case_id=case_id, since=middle)
    assert [item.field_key for item in since.items] == ["status", "priority"]
    until = await _overrides(session, role, case_id=case_id, until=middle)
    assert [item.field_key for item in until.items] == ["severity"]
    later = datetime.now(UTC) + timedelta(days=1)
    assert (await _overrides(session, role, case_id=case_id, since=later)).items == []

    # The case feed marks overridden events and the events that overrode them.
    feed = await cases.events.list_events_with_users(case_id)
    marks = [
        (
            event.root.type.value,
            event.root.actor.actor_type.value,
            event.root.overridden_by.actor_id
            if event.root.overridden_by is not None
            else None,
            event.root.is_override,
        )
        for event in reversed(feed.events)
        if event.root.type.value != "case_viewed"
    ]
    assert marks == [
        ("case_created", "user", None, False),
        ("severity_changed", "agent", alice.id, False),
        ("severity_changed", "user", None, True),
        ("severity_changed", "user", None, False),
        ("priority_changed", "user", alice.id, False),
        ("priority_changed", "user", None, True),
        ("status_changed", "agent", alice.id, False),
        ("status_changed", "user", None, True),
    ]
    assert alice.id in {user.id for user in feed.users}


async def test_overriding_values_an_agent_created_the_case_with(
    session: AsyncSession, role: Role, alice: User, agent_session: AgentSession
) -> None:
    fields = CaseFieldsService(session=session, role=role)
    await fields.create_field(CaseFieldCreate(name="hostname", type=SqlType.TEXT))
    await fields.create_field(CaseFieldCreate(name="owner", type=SqlType.TEXT))
    cases = CasesService(session=session, role=role)
    with as_agent(agent_session):
        case = await cases.create_case(
            CaseCreate(
                summary="Ransomware",
                description="EDR alert",
                status=CaseStatus.NEW,
                # Unknown is no value: the create case action's default.
                priority=CasePriority.UNKNOWN,
                severity=CaseSeverity.HIGH,
                fields={"hostname": "web-1"},
            )
        )
    case_id = case.id

    # Alice changes values the agent set, and ones it didn't.
    await _update_case(
        cases,
        case_id,
        CaseUpdate(
            severity=CaseSeverity.LOW,
            priority=CasePriority.HIGH,
            fields={"hostname": "web-2", "owner": "alice"},
        ),
    )

    page = await _overrides(session, role, case_id=case_id)
    assert sorted(
        (item.field_key, item.old, item.new, item.overridden.value)
        for item in page.items
    ) == [
        ("field:hostname", "web-1", "web-2", "web-1"),
        ("severity", "high", "low", "high"),
    ]
    for item in page.items:
        assert item.overridden.actor is not None
        assert item.overridden.actor.actor_id == agent_session.id
        assert item.actor is not None
        assert item.actor.actor_id == alice.id

    # The agent's case created event shows who overrode it.
    feed = await cases.events.list_events_with_users(case_id)
    marks = {
        event.root.type.value: (
            event.root.overridden_by.actor_id
            if event.root.overridden_by is not None
            else None,
            event.root.is_override,
        )
        for event in feed.events
        if event.root.type.value != "case_viewed"
    }
    assert marks == {
        "case_created": (alice.id, False),
        "severity_changed": (None, True),
        "priority_changed": (None, False),
        "fields_changed": (None, True),
    }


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


async def test_table_row_overrides(
    session: AsyncSession,
    role: Role,
    alice: User,
    agent_session: AgentSession,
    table: Table,
) -> None:
    tables = TablesService(session=session, role=role)

    with as_agent(agent_session):
        row = await tables.insert_row(
            table, TableRowInsert(data={"key": "a", "severity": "low", "score": 1})
        )
        await session.commit()
    row_id = row["id"]

    async def update(values: dict[str, object]) -> None:
        await tables.update_row(table, row_id, values)
        await session.commit()

    # Each of Alice's updates overrides the agent's value for its column.
    await update({"score": 2})
    await update({"severity": "high"})
    # Her own earlier score is not an override.
    await update({"score": 3})
    with via_workflow():
        await update({"severity": "medium"})
    # A delete overrides the row's latest line: every column it set.
    await tables.delete_row(table, row_id)
    await session.commit()

    page = await _overrides(session, role, table_id=table.id)
    assert [
        (item.kind, item.row_id, item.columns, item.overridden.value)
        for item in page.items
    ] == [
        (OverrideKind.TABLE_ROW, row_id, ["severity"], {"severity": "medium"}),
        (OverrideKind.TABLE_ROW, row_id, ["severity"], {"severity": "low"}),
        (OverrideKind.TABLE_ROW, row_id, ["score"], {"score": 1}),
    ]
    assert [(item.old, item.new) for item in page.items[1:]] == [
        ({"severity": "low"}, {"severity": "high"}),
        ({"score": 1}, {"score": 2}),
    ]
    assert page.items[0].new is None
    overridden = [item.overridden.actor for item in page.items]
    assert [
        (actor.actor_type, actor.via) for actor in overridden if actor is not None
    ] == [
        (ChangeActorType.USER, ChangeVia.WORKFLOW),
        (ChangeActorType.AGENT, None),
        (ChangeActorType.AGENT, None),
    ]
    by_row = await _overrides(session, role, table_id=table.id, row_id=row_id)
    assert [item.id for item in by_row.items] == [item.id for item in page.items]
    other_row = await _overrides(session, role, table_id=table.id, row_id=uuid.uuid4())
    assert other_row.items == []

    # The row's history marks the agent's and the workflow's lines.
    history = await history_router.list_row_history(
        role=role,
        session=session,
        table_id=table.id,
        row_id=row_id,
        limit=100,
        cursor=None,
    )
    assert [
        (
            line.operation.value,
            line.overridden_by.actor_id if line.overridden_by is not None else None,
        )
        for line in reversed(history.items)
    ] == [
        ("insert", alice.id),
        ("update", None),
        ("update", None),
        ("update", None),
        ("update", alice.id),
        ("delete", None),
    ]


async def test_overrides_need_the_scope_of_each_kind(
    session: AsyncSession,
    role: Role,
    agent_session: AgentSession,
    table: Table,
) -> None:
    cases = CasesService(session=session, role=role)
    tables = TablesService(session=session, role=role)
    case = await cases.create_case(
        CaseCreate(
            summary="Malware",
            description="EDR alert",
            status=CaseStatus.NEW,
            priority=CasePriority.LOW,
            severity=CaseSeverity.LOW,
        )
    )
    with as_agent(agent_session):
        await _update_case(cases, case.id, CaseUpdate(severity=CaseSeverity.HIGH))
        row = await tables.insert_row(table, TableRowInsert(data={"key": "a"}))
        await session.commit()
    await _update_case(cases, case.id, CaseUpdate(severity=CaseSeverity.LOW))
    await tables.update_row(table, row["id"], {"key": "b"})
    await session.commit()

    # Both kinds, newest first.
    page = await _overrides(session, role)
    mine = [
        item.kind
        for item in page.items
        if item.case_id == case.id or item.table_id == table.id
    ]
    assert mine == [OverrideKind.TABLE_ROW, OverrideKind.CASE]

    # A viewer of cases only sees case overrides, and can't ask for a table's.
    case_reader = role.model_copy(update={"scopes": frozenset({"case:read"})})
    page = await _overrides(session, case_reader)
    assert {item.kind for item in page.items} == {OverrideKind.CASE}
    with pytest.raises(ScopeDeniedError):
        await _overrides(session, case_reader, table_id=table.id)
    nobody = role.model_copy(update={"scopes": frozenset({"workflow:read"})})
    with pytest.raises(ScopeDeniedError):
        await _overrides(session, nobody)

    with pytest.raises(HTTPException) as both:
        await _overrides(session, role, case_id=case.id, table_id=table.id)
    assert both.value.status_code == 400
    with pytest.raises(HTTPException) as row_only:
        await _overrides(session, role, row_id=row["id"])
    assert row_only.value.status_code == 400
