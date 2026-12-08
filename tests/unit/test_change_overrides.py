"""End to end: a person's direct change to an agent's or a workflow's value is an override.

Drives the real cases and tables services against Postgres as an agent, a
workflow, an MCP client and a person, then reads the overrides back through
the ``GET /overrides`` route, the case feed and a row's history.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from tests.unit.change_actors import (
    as_agent,
    create_agent_session,
    create_user,
    user_role,
    via_workflow,
)
from tracecat.auth.types import Role
from tracecat.cases.enums import CasePriority, CaseSeverity, CaseStatus
from tracecat.cases.schemas import (
    CaseCreate,
    CaseFieldCreate,
    CaseTaskCreate,
    CaseTaskUpdate,
    CaseUpdate,
)
from tracecat.cases.service import CaseFieldsService, CasesService, CaseTasksService
from tracecat.change_sets import router as overrides_router
from tracecat.change_sets.enums import ChangeActorType, ChangeVia, OverrideKind
from tracecat.change_sets.schemas import OverrideListRead
from tracecat.db.models import AgentSession, Table, User, Workspace
from tracecat.exceptions import ScopeDeniedError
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
    return await create_user(session, "alice")


@pytest.fixture
def role(svc_workspace: Workspace, alice: User) -> Role:
    return user_role(svc_workspace, alice)


@pytest.fixture
async def agent_session(
    session: AsyncSession, svc_workspace: Workspace
) -> AgentSession:
    return await create_agent_session(session, svc_workspace)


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
        filters=overrides_router.override_filters(
            case_id=case_id,
            table_id=table_id,
            row_id=row_id,
            agent_preset_version_id=agent_preset_version_id,
            since=since,
            until=until,
        ),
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
    session: AsyncSession,
    role: Role,
    alice: User,
    agent_session: AgentSession,
    table: Table,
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
    assert [(actor.actor_type, actor.via) for actor in overridden] == [
        (ChangeActorType.AGENT, ChangeVia.MCP),
        (ChangeActorType.USER, ChangeVia.WORKFLOW),
        (ChangeActorType.AGENT, None),
    ]
    agent_actor = overridden[2]
    assert agent_actor.actor_id == agent_session.id
    assert agent_actor.actor_name == "Triage"
    for item in page.items:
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
    # A time without a zone is UTC.
    naive = middle.astimezone(UTC).replace(tzinfo=None)
    naive_since = await _overrides(session, role, case_id=case_id, since=naive)
    assert [item.id for item in naive_since.items] == [item.id for item in since.items]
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

    # Table rows are listed with cases, newest first.
    tables = TablesService(session=session, role=role)
    with as_agent(agent_session):
        row = await tables.insert_row(table, TableRowInsert(data={"key": "a"}))
        await session.commit()
    await tables.update_row(table, row["id"], {"key": "b"})
    await session.commit()
    page = await _overrides(session, role)
    assert [item.kind for item in page.items] == [
        OverrideKind.TABLE_ROW,
        OverrideKind.CASE,
        OverrideKind.CASE,
        OverrideKind.CASE,
    ]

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
        await _overrides(session, role, case_id=case_id, table_id=table.id)
    assert both.value.status_code == 400
    with pytest.raises(HTTPException) as row_only:
        await _overrides(session, role, row_id=row["id"])
    assert row_only.value.status_code == 400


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

    # Alice changes values the agent set, and ones it didn't. Moving the
    # case along from the status it was created with is progress, not an
    # override.
    await _update_case(
        cases,
        case_id,
        CaseUpdate(
            status=CaseStatus.IN_PROGRESS,
            severity=CaseSeverity.LOW,
            priority=CasePriority.HIGH,
            fields={"hostname": "web-2", "owner": "alice"},
        ),
    )
    # Deleting the case the agent created is not an override either.
    case = await cases.get_case(case_id)
    assert case is not None
    await cases.delete_case(case)

    page = await _overrides(session, role, case_id=case_id)
    assert sorted(
        (item.field_key, item.old, item.new, item.overridden.value)
        for item in page.items
    ) == [
        ("field:hostname", "web-1", "web-2", "web-1"),
        ("severity", "high", "low", "high"),
    ]
    for item in page.items:
        assert item.overridden.actor.actor_id == agent_session.id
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
        "status_changed": (None, False),
        "severity_changed": (None, True),
        "priority_changed": (None, False),
        "fields_changed": (None, True),
        "case_deleted": (None, False),
    }


async def test_overriding_a_task_an_agent_created(
    session: AsyncSession, role: Role, alice: User, agent_session: AgentSession
) -> None:
    cases = CasesService(session=session, role=role)
    case = await cases.create_case(
        CaseCreate(
            summary="Phishing",
            description="",
            status=CaseStatus.NEW,
            priority=CasePriority.LOW,
            severity=CaseSeverity.LOW,
        )
    )
    tasks = CaseTasksService(session=session, role=role)
    with as_agent(agent_session):
        task = await tasks.create_task(
            case.id, CaseTaskCreate(title="Isolate host", priority=CasePriority.HIGH)
        )
    await tasks.update_task(
        task.id,
        CaseTaskUpdate(title="Isolate web-1", priority=CasePriority.MEDIUM),
    )

    page = await _overrides(session, role, case_id=case.id)
    assert sorted((item.field_key, item.overridden.value) for item in page.items) == [
        (f"task:{task.id}:priority", "high"),
        (f"task:{task.id}:title", "Isolate host"),
    ]
    assert all(item.actor.actor_id == alice.id for item in page.items)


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

    # Alice overrides the agent's score.
    await update({"score": 2})
    # Each column's previous change counts, not the row's latest change: her
    # own score does not hide the agent's severity.
    await update({"severity": "high", "score": 3})
    # Her own earlier score is not an override.
    await update({"score": 4})
    with via_workflow():
        await update({"severity": "medium"})
    # A delete changes every column. The workflow's severity and the agent's
    # key are both automated; only the most recent, the workflow's, counts.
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
        ({"severity": "low", "score": 2}, {"severity": "high", "score": 3}),
        ({"score": 1}, {"score": 2}),
    ]
    assert page.items[0].new is None
    assert [
        (item.overridden.actor.actor_type, item.overridden.actor.via)
        for item in page.items
    ] == [
        (ChangeActorType.USER, ChangeVia.WORKFLOW),
        (ChangeActorType.AGENT, None),
        (ChangeActorType.AGENT, None),
    ]
    by_row = await _overrides(session, role, table_id=table.id, row_id=row_id)
    assert [item.id for item in by_row.items] == [item.id for item in page.items]
    other_row = await _overrides(session, role, table_id=table.id, row_id=uuid.uuid4())
    assert other_row.items == []

    # The row's history marks the agent's and the workflow's lines, and the
    # lines that overrode them.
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
            line.is_override,
        )
        for line in reversed(history.items)
    ] == [
        ("insert", alice.id, False),
        ("update", None, True),
        ("update", None, True),
        ("update", None, False),
        ("update", alice.id, False),
        ("delete", None, True),
    ]


async def test_table_override_cells_too_deep_to_serialize_are_stubbed(
    session: AsyncSession, role: Role, agent_session: AgentSession
) -> None:
    """A deeply nested JSONB cell in an override is served as a stub.

    SQL caps cells by size only, so the reader stubs a cell Pydantic cannot
    serialize instead of failing the whole page.
    """
    tables = TablesService(session=session, role=role)
    table = await tables.create_table(
        TableCreate(
            name=f"deep_{uuid.uuid4().hex[:8]}",
            columns=[TableColumnCreate(name="detail", type=SqlType.JSONB)],
        )
    )
    await session.commit()
    deep: object = 1
    for _ in range(260):
        deep = {"a": deep}
    with as_agent(agent_session):
        row = await tables.insert_row(table, TableRowInsert(data={"detail": deep}))
        await session.commit()
    await tables.update_row(table, row["id"], {"detail": {"a": 1}})
    await session.commit()

    page = await _overrides(session, role, table_id=table.id)
    [item] = page.model_dump(mode="json")["items"]
    stub = item["overridden"]["value"]["detail"]
    assert set(stub) == {"truncated", "sha256", "bytes"}
    assert stub["truncated"] is True
    assert len(stub["sha256"]) == 64
    int(stub["sha256"], 16)
    assert isinstance(stub["bytes"], int) and stub["bytes"] > 0
    assert item["new"] == {"detail": {"a": 1}}
