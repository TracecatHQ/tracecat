"""Workflow activity: stored events with change sets, run-view dedupe and run merging."""

from __future__ import annotations

import base64
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import cast

import meteorjson as orjson
import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.api.workflow.v1 import WorkflowExecutionInfo
from temporalio.client import WorkflowExecution, WorkflowExecutionStatus
from temporalio.common import TypedSearchAttributes
from temporalio.converter import DataConverter

from tests.unit.change_actors import as_agent, create_agent_session, via_workflow
from tracecat.auth.types import Role
from tracecat.authz.scopes import ADMIN_SCOPES
from tracecat.change_sets.enums import ChangeActorType, ChangeVia
from tracecat.db.models import (
    CaseTrigger,
    ChangeSet,
    Schedule,
    ServiceAccount,
    User,
    Workflow,
    WorkflowDefinition,
    WorkflowEvent,
    Workspace,
)
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.mcp.schemas import WorkflowEditDocument
from tracecat.pagination import CursorPaginationParams, PageParams, PaginationError
from tracecat.workflow.actions.schemas import ActionCreate, ActionUpdate
from tracecat.workflow.actions.service import WorkflowActionService
from tracecat.workflow.case_triggers.schemas import CaseTriggerUpdate
from tracecat.workflow.case_triggers.service import CaseTriggersService
from tracecat.workflow.events import activity as activity_module
from tracecat.workflow.events import service as events_service
from tracecat.workflow.events.activity import (
    WorkflowActivityService,
    _encode_cursor,
    _EventCursor,
    _run_started_activity,
    _RunCursor,
)
from tracecat.workflow.events.enums import WorkflowEventType
from tracecat.workflow.events.schemas import (
    RunStartedActivity,
    RunViewedActivity,
    WorkflowActivityRead,
    WorkflowDefinitionChange,
    WorkflowDeletedActivity,
    WorkflowPublishedActivity,
    WorkflowScheduleChange,
    WorkflowSettingsChange,
    WorkflowUpdatedActivity,
    WorkflowUpdatedEvent,
)
from tracecat.workflow.events.service import WorkflowEventsService
from tracecat.workflow.events.types import DRAFT_SECTIONS
from tracecat.workflow.executions.enums import (
    TemporalSearchAttr,
    TriggerType,
    WorkflowExecutionStatusLiteral,
)
from tracecat.workflow.executions.schemas import WorkflowExecutionStatusFilterMode
from tracecat.workflow.executions.service import WorkflowExecutionsPage
from tracecat.workflow.graph.service import WorkflowGraphService
from tracecat.workflow.management import draft
from tracecat.workflow.management.management import WorkflowsManagementService
from tracecat.workflow.management.schemas import (
    GraphOperation,
    GraphOperationType,
    WorkflowCreate,
    WorkflowUpdate,
)
from tracecat.workflow.schedules import bridge
from tracecat.workflow.schedules.schemas import ScheduleUpdate
from tracecat.workflow.schedules.service import WorkflowSchedulesService

pytestmark = pytest.mark.usefixtures("db")


async def _events(session: AsyncSession, workflow_id: uuid.UUID) -> list[WorkflowEvent]:
    result = await session.execute(
        select(WorkflowEvent)
        .where(WorkflowEvent.workflow_id == workflow_id)
        .order_by(WorkflowEvent.seq)
    )
    return list(result.scalars().all())


async def _updates(
    session: AsyncSession, workflow_id: uuid.UUID
) -> list[WorkflowUpdatedEvent]:
    return [
        WorkflowUpdatedEvent.model_validate(event.data)
        for event in await _events(session, workflow_id)
        if event.type == WorkflowEventType.WORKFLOW_UPDATED
    ]


async def _create_workflow(
    session: AsyncSession, role: Role, title: str = "Activity test"
) -> WorkflowUUID:
    mgmt = WorkflowsManagementService(session, role=role)
    workflow = await mgmt.create_workflow(WorkflowCreate(title=title))
    return WorkflowUUID.new(workflow.id)


@pytest.mark.anyio
async def test_updates_record_old_and_new_and_never_rewrite_rows(
    session: AsyncSession, svc_role: Role
) -> None:
    mgmt = WorkflowsManagementService(session, role=svc_role)
    wf_id = await _create_workflow(session, svc_role)
    await mgmt.update_workflow(wf_id, WorkflowUpdate(title="Renamed"))
    first = (await _events(session, wf_id))[-1]
    first_data = dict(first.data)
    # Same value again: nothing changed, so nothing is written.
    await mgmt.update_workflow(wf_id, WorkflowUpdate(title="Renamed"))
    await mgmt.update_workflow(wf_id, WorkflowUpdate(description="New"))

    events = await _events(session, wf_id)
    assert [event.type for event in events] == [
        WorkflowEventType.WORKFLOW_CREATED,
        WorkflowEventType.WORKFLOW_UPDATED,
        WorkflowEventType.WORKFLOW_UPDATED,
    ]
    await session.refresh(events[1])
    assert events[1].data == first_data
    renamed, described = await _updates(session, wf_id)
    assert renamed.metadata == WorkflowSettingsChange(
        old={"title": "Activity test"}, new={"title": "Renamed"}
    )
    assert renamed.definition is None and renamed.schedules == []
    assert described.metadata is not None
    assert described.metadata.new == {"description": "New"}
    assert all(event.change_set_id is not None for event in events)
    assert len({event.change_set_id for event in events}) == len(events)


@pytest.fixture
async def service_account_role(session: AsyncSession, svc_workspace: Workspace) -> Role:
    account = ServiceAccount(
        organization_id=svc_workspace.organization_id,
        workspace_id=svc_workspace.id,
        name="Deploy bot",
    )
    session.add(account)
    await session.commit()
    return Role(
        type="service_account",
        workspace_id=svc_workspace.id,
        organization_id=svc_workspace.organization_id,
        service_account_id=account.id,
        service_id="tracecat-api",
        scopes=ADMIN_SCOPES,
    )


@pytest.mark.anyio
async def test_events_name_each_kind_of_actor(
    session: AsyncSession,
    svc_role: Role,
    svc_workspace: Workspace,
    service_account_role: Role,
    fake_executions: _FakeExecutions,
) -> None:
    wf_id = await _create_workflow(session, svc_role)
    agent = await create_agent_session(session, svc_workspace)
    mcp_role = svc_role.model_copy(update={"service_id": "tracecat-mcp"})
    system_role = Role(
        type="service",
        workspace_id=svc_role.workspace_id,
        organization_id=svc_role.organization_id,
        service_id="tracecat-runner",
        scopes=ADMIN_SCOPES,
    )

    async def rename(role: Role, title: str) -> None:
        await WorkflowsManagementService(session, role=role).update_workflow(
            wf_id, WorkflowUpdate(title=title)
        )

    with as_agent(agent):
        await rename(svc_role, "By agent")
    await rename(mcp_role, "By MCP")
    await rename(service_account_role, "By service account")
    await rename(system_role, "By Tracecat")
    with via_workflow():
        await rename(svc_role, "Via workflow")
    await rename(svc_role, "By user")

    page = await WorkflowActivityService(session, role=svc_role).list_activity(
        wf_id, PageParams(limit=10)
    )
    actors = [
        (item.actor.actor_type, item.actor.via)
        for item in page.items
        if isinstance(item, WorkflowUpdatedActivity) and item.actor is not None
    ]
    assert actors == [
        (ChangeActorType.USER, None),
        (ChangeActorType.USER, ChangeVia.WORKFLOW),
        (ChangeActorType.SYSTEM, None),
        (ChangeActorType.SERVICE_ACCOUNT, None),
        (ChangeActorType.AGENT, ChangeVia.MCP),
        (ChangeActorType.AGENT, None),
    ]
    by_agent = page.items[-2]
    assert isinstance(by_agent, WorkflowUpdatedActivity)
    assert by_agent.actor is not None
    assert by_agent.actor.actor_id == agent.id
    assert by_agent.actor.actor_name == "Triage"
    assert by_agent.actor.on_behalf_of_user_id == svc_role.user_id
    by_account = page.items[3]
    assert isinstance(by_account, WorkflowUpdatedActivity)
    assert by_account.actor is not None
    assert by_account.actor.actor_name == "Deploy bot"


@pytest.mark.anyio
async def test_action_edits_record_refs_only(
    session: AsyncSession, svc_role: Role
) -> None:
    wf_id = await _create_workflow(session, svc_role)
    actions = WorkflowActionService(session, role=svc_role)
    first = await actions.create_action(
        ActionCreate(
            workflow_id=wf_id,
            type="core.transform.reshape",
            title="Step 1",
            inputs="value: secret-ish",
        )
    )
    await actions.create_action(
        ActionCreate(
            workflow_id=wf_id,
            type="core.transform.reshape",
            title="Step 2",
            inputs="value: 2",
            upstream_edges=[{"source_id": str(first.id), "source_type": "udf"}],
        )
    )
    # Layout-only: no event.
    await actions.update_action(first, ActionUpdate(position_x=50.0))
    await actions.update_action(first, ActionUpdate(inputs="value: changed"))
    await actions.delete_action(first)

    added_1, added_2, edited, removed = await _updates(session, wf_id)
    assert added_1.definition == WorkflowDefinitionChange(actions_added=["step_1"])
    assert added_2.definition == WorkflowDefinitionChange(actions_added=["step_2"])
    assert edited.definition == WorkflowDefinitionChange(actions_edited=["step_1"])
    # Deleting step 1 also drops step 2's edge from it.
    assert removed.definition == WorkflowDefinitionChange(
        actions_removed=["step_1"], actions_edited=["step_2"]
    )
    stored = [event.data for event in await _events(session, wf_id)]
    assert "secret-ish" not in str(stored)


@pytest.mark.anyio
async def test_expects_reorder_records_expects_not_internal_order(
    session: AsyncSession, svc_role: Role
) -> None:
    wf_id = await _create_workflow(session, svc_role)
    events = WorkflowEventsService(session, role=svc_role)
    async with events.recording_update(wf_id, DRAFT_SECTIONS):
        await session.execute(
            update(Workflow)
            .where(Workflow.id == wf_id)
            .values(expects_order=["b", "a"])
        )

    [reordered] = await _updates(session, wf_id)
    assert reordered.definition == WorkflowDefinitionChange(settings=["expects"])


@pytest.mark.anyio
async def test_update_workflow_records_expects_reorder(
    session: AsyncSession, svc_role: Role
) -> None:
    wf_id = await _create_workflow(session, svc_role)
    mgmt = WorkflowsManagementService(session, role=svc_role)
    fields = {"a": {"type": "str"}, "b": {"type": "int"}}
    await mgmt.update_workflow(wf_id, WorkflowUpdate(expects=fields))
    before = len(await _updates(session, wf_id))
    reordered = {"b": fields["b"], "a": fields["a"]}
    await mgmt.update_workflow(wf_id, WorkflowUpdate(expects=reordered))

    [reorder] = (await _updates(session, wf_id))[before:]
    assert reorder.definition == WorkflowDefinitionChange(settings=["expects"])


@pytest.mark.anyio
async def test_graph_and_restore_record_definition_changes(
    session: AsyncSession, svc_role: Role
) -> None:
    mgmt = WorkflowsManagementService(session, role=svc_role)
    wf_id = await _create_workflow(session, svc_role)
    graph = WorkflowGraphService(session, role=svc_role)
    workflow = await mgmt.get_workflow(wf_id)
    assert workflow is not None

    await graph.apply_operations(
        wf_id,
        workflow.graph_version,
        [
            GraphOperation(
                type=GraphOperationType.UPDATE_VIEWPORT,
                payload={"x": 1.0, "y": 2.0, "zoom": 1.0},
            )
        ],
    )
    assert await _updates(session, wf_id) == []
    await graph.apply_operations(
        wf_id,
        workflow.graph_version,
        [
            GraphOperation(
                type=GraphOperationType.ADD_NODE,
                payload={"type": "core.transform.reshape", "title": "Step"},
            )
        ],
    )
    [added] = await _updates(session, wf_id)
    assert added.definition == WorkflowDefinitionChange(actions_added=["step"])

    definition = WorkflowDefinition(
        workspace_id=svc_role.workspace_id,
        workflow_id=wf_id,
        version=1,
        content={
            "title": "Restored title",
            "description": "",
            "entrypoint": {"ref": "start"},
            "actions": [
                {
                    "ref": "start",
                    "action": "core.transform.reshape",
                    "args": {"value": "restored"},
                }
            ],
            "config": {"scheduler": "static"},
        },
    )
    session.add(definition)
    await session.commit()
    loaded = await mgmt.get_workflow(wf_id)
    assert loaded is not None
    await mgmt.restore_workflow_definition(loaded, definition)
    restored = (await _updates(session, wf_id))[-1]
    assert restored.definition is not None
    assert restored.definition.actions_added == ["start"]
    assert restored.definition.actions_removed == ["step"]
    assert restored.metadata is not None
    assert restored.metadata.new["title"] == "Restored title"
    assert restored.metadata.new["version"] == 1


async def _add_schedule(
    session: AsyncSession, role: Role, wf_id: uuid.UUID
) -> Schedule:
    schedule = Schedule(
        workspace_id=role.workspace_id,
        workflow_id=wf_id,
        every=timedelta(hours=1),
        inputs={},
        status="offline",
        timeout=0,
    )
    session.add(schedule)
    await session.commit()
    return schedule


@pytest.mark.anyio
async def test_standalone_schedule_edits_record_old_and_new(
    session: AsyncSession, svc_role: Role, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _noop(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(bridge, "update_schedule", _noop)
    monkeypatch.setattr(bridge, "delete_schedule", _noop)
    wf_id = await _create_workflow(session, svc_role)
    schedule = await _add_schedule(session, svc_role, wf_id)
    schedules = WorkflowSchedulesService(session, role=svc_role)

    await schedules.update_schedule(schedule.id, ScheduleUpdate(status="online"))
    await schedules.delete_schedule(schedule.id)

    updated, deleted = await _updates(session, wf_id)
    assert updated.schedules == [
        WorkflowScheduleChange(
            schedule_id=schedule.id, old={"status": "offline"}, new={"status": "online"}
        )
    ]
    [removal] = deleted.schedules
    assert removal.new is None
    assert removal.old is not None
    assert removal.old["status"] == "online"
    assert removal.old["every"] == "PT1H"


@pytest.mark.anyio
async def test_nested_recording_writes_one_event(
    session: AsyncSession, svc_role: Role, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _noop(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(bridge, "delete_schedule", _noop)
    wf_id = await _create_workflow(session, svc_role)
    schedule = await _add_schedule(session, svc_role, wf_id)
    schedules = WorkflowSchedulesService(session, role=svc_role)

    async with schedules.events.recording_update(wf_id):
        await session.execute(
            update(Workflow).where(Workflow.id == wf_id).values(title="Renamed")
        )
        # Its own block reads only schedules; the outer block's sections win.
        await schedules.delete_schedule(schedule.id, commit=False)
    await session.commit()

    [recorded] = await _updates(session, wf_id)
    assert recorded.metadata == WorkflowSettingsChange(
        old={"title": "Activity test"}, new={"title": "Renamed"}
    )
    assert [change.schedule_id for change in recorded.schedules] == [schedule.id]


@pytest.mark.anyio
async def test_draft_edit_writes_one_event_for_every_section(
    session: AsyncSession, svc_role: Role, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _create_schedule(*, schedule_id: uuid.UUID, **_kwargs: object):
        return SimpleNamespace(id=str(schedule_id))

    monkeypatch.setattr(bridge, "create_schedule", _create_schedule)
    wf_id = await _create_workflow(session, svc_role, title="Draft edit")
    mgmt = WorkflowsManagementService(session, role=svc_role)
    loaded = await mgmt.get_workflow(wf_id, for_update=True)
    assert loaded is not None
    original = draft.build_workflow_edit_document(
        cast(draft._WorkflowEditDocumentSource, loaded)
    )
    payload = draft.workflow_edit_document_payload(original)
    payload["metadata"]["title"] = "Draft edited"
    payload["schedules"] = [
        {"status": "offline", "every": "PT1H", "inputs": {}, "timeout": 0}
    ]
    payload["case_trigger"] = {
        "status": "offline",
        "event_types": [],
        "tag_filters": ["phishing"],
    }

    await draft.persist_workflow_edit_document(
        role=svc_role,
        service=mgmt,
        workflow=loaded,
        original_document=original,
        updated_document=WorkflowEditDocument.model_validate(payload),
    )

    [update] = await _updates(session, wf_id)
    assert update.metadata == WorkflowSettingsChange(
        old={"title": "Draft edit"}, new={"title": "Draft edited"}
    )
    [added] = update.schedules
    assert added.old is None
    assert added.new is not None
    assert added.new["every"] == "PT1H"
    assert update.case_trigger == WorkflowSettingsChange(
        old={"tag_filters": []}, new={"tag_filters": ["phishing"]}
    )


@pytest.mark.anyio
async def test_case_trigger_edits_record_old_and_new(
    session: AsyncSession, svc_role: Role
) -> None:
    wf_id = await _create_workflow(session, svc_role)
    service = CaseTriggersService(session, role=svc_role)

    await service.update_case_trigger(
        wf_id, CaseTriggerUpdate(tag_filters=["phishing"]), create_missing_tags=True
    )
    # A deferred commit still records, in the caller's transaction.
    await service.update_case_trigger(
        wf_id, CaseTriggerUpdate(tag_filters=[]), commit=False
    )
    await session.commit()

    added, removed = await _updates(session, wf_id)
    assert added.case_trigger == WorkflowSettingsChange(
        old={"tag_filters": []}, new={"tag_filters": ["phishing"]}
    )
    assert removed.case_trigger == WorkflowSettingsChange(
        old={"tag_filters": ["phishing"]}, new={"tag_filters": []}
    )
    stored = await session.scalar(
        select(CaseTrigger.tag_filters).where(CaseTrigger.workflow_id == wf_id)
    )
    assert stored == []


@pytest.mark.anyio
async def test_history_outlives_deleted_workflow(
    session: AsyncSession, svc_role: Role, fake_executions: _FakeExecutions
) -> None:
    mgmt = WorkflowsManagementService(session, role=svc_role)
    wf_id = await _create_workflow(session, svc_role, title="Short lived")
    await mgmt.delete_workflow(wf_id)

    assert await session.scalar(select(Workflow.id).where(Workflow.id == wf_id)) is None
    page = await WorkflowActivityService(session, role=svc_role).list_activity(
        wf_id, PageParams()
    )
    deleted, created = page.items
    assert isinstance(deleted, WorkflowDeletedActivity)
    assert deleted.title == "Short lived"
    assert deleted.actor is not None
    assert deleted.actor.actor_id == svc_role.user_id
    assert created.type == WorkflowEventType.WORKFLOW_CREATED


@pytest.mark.anyio
async def test_record_run_viewed_has_change_set_and_dedupes(
    session: AsyncSession, svc_role: Role, monkeypatch: pytest.MonkeyPatch
) -> None:
    wf_id = await _create_workflow(session, svc_role, title="View test")
    exec_id = f"{wf_id.short()}:exec-{uuid.uuid4().hex}"
    other_exec_id = f"{wf_id.short()}:exec-{uuid.uuid4().hex}"

    service = WorkflowEventsService(session, role=svc_role)
    assert await service.record_run_viewed(wf_id, exec_id) is True
    assert await service.record_run_viewed(wf_id, exec_id) is False
    assert await service.record_run_viewed(wf_id, other_exec_id) is True
    monkeypatch.setattr(events_service, "RUN_VIEW_EVENT_DEDUP_WINDOW", timedelta(0))
    assert await service.record_run_viewed(wf_id, exec_id) is True
    await session.commit()

    views = [
        event
        for event in await _events(session, wf_id)
        if event.type == WorkflowEventType.RUN_VIEWED
    ]
    assert len(views) == 3
    change_set = await session.scalar(
        select(ChangeSet).where(ChangeSet.id == views[0].change_set_id)
    )
    assert change_set is not None
    assert change_set.actor_type == ChangeActorType.USER
    assert change_set.actor_id == svc_role.user_id


@pytest.mark.anyio
async def test_record_run_viewed_skips_unknown_workflow(
    session: AsyncSession, svc_role: Role
) -> None:
    wf_id = WorkflowUUID.new_uuid4()
    service = WorkflowEventsService(session, role=svc_role)
    assert (
        await service.record_run_viewed(wf_id, f"{wf_id.short()}:exec-deleted") is False
    )


def test_run_started_activity_names_trigger_user_or_system() -> None:
    user_id = uuid.uuid4()
    by_user = _run_started_activity(
        _run(
            datetime.now(UTC),
            None,
            "y",
            search_attributes=TypedSearchAttributes(
                [
                    TemporalSearchAttr.TRIGGERED_BY_USER_ID.create_pair(str(user_id)),
                    TriggerType.MANUAL.to_temporal_search_attr_pair(),
                ]
            ),
        )
    )
    assert by_user.actor is not None
    assert by_user.actor.actor_type == ChangeActorType.USER
    assert by_user.actor.actor_id == user_id
    assert by_user.trigger_type == TriggerType.MANUAL
    by_webhook = _run_started_activity(_run(datetime.now(UTC), None, "z"))
    assert by_webhook.actor is not None
    assert by_webhook.actor.actor_type == ChangeActorType.SYSTEM


@pytest.mark.anyio
async def test_list_activity_lists_each_update_on_its_own(
    session: AsyncSession,
    svc_role: Role,
    service_account_role: Role,
    fake_executions: _FakeExecutions,
) -> None:
    wf_id = await _new_workflow(session, svc_role)
    by_user = WorkflowsManagementService(session, role=svc_role)
    by_account = WorkflowsManagementService(session, role=service_account_role)
    await by_user.update_workflow(wf_id, WorkflowUpdate(title="One"))
    await by_user.update_workflow(wf_id, WorkflowUpdate(title="Two"))
    await by_user.update_workflow(wf_id, WorkflowUpdate(description="D"))
    await by_account.update_workflow(wf_id, WorkflowUpdate(title="Three"))
    await by_user.update_workflow(wf_id, WorkflowUpdate(title="Four"))

    service = WorkflowActivityService(session, role=svc_role)
    for limit in (1, 2, 10):
        items: list[WorkflowActivityRead] = []
        cursor: str | None = None
        while True:
            page = await service.list_activity(
                wf_id, PageParams(limit=limit, cursor=cursor)
            )
            items.extend(page.items)
            if not page.has_more:
                break
            cursor = page.next_cursor
        updates = [item for item in items if isinstance(item, WorkflowUpdatedActivity)]
        assert [
            update.metadata.new if update.metadata else None for update in updates
        ] == [
            {"title": "Four"},
            {"title": "Three"},
            {"description": "D"},
            {"title": "Two"},
            {"title": "One"},
        ]


@pytest.mark.anyio
async def test_list_activity_resolves_actor_users(
    session: AsyncSession, svc_role: Role, fake_executions: _FakeExecutions
) -> None:
    assert svc_role.user_id is not None
    session.add(
        User(
            id=svc_role.user_id,
            email=f"test-{uuid.uuid4()}@example.com",
            hashed_password="test_password",
            is_active=True,
            is_verified=True,
            is_superuser=False,
            last_login_at=None,
        )
    )
    await session.commit()
    wf_id = await _create_workflow(session, svc_role, title="Users test")
    await WorkflowsManagementService(session, role=svc_role).update_workflow(
        wf_id, WorkflowUpdate(description="New")
    )
    started = datetime.now(UTC) - timedelta(hours=1)
    fake_executions.set_runs([_run(started, None, "by-user", user=svc_role.user_id)])

    page = await WorkflowActivityService(session, role=svc_role).list_activity(
        wf_id, PageParams(limit=3)
    )

    updated, _, run = page.items
    assert isinstance(updated, WorkflowUpdatedActivity)
    assert updated.actor is not None
    assert updated.actor.actor_id == svc_role.user_id
    assert isinstance(run, RunStartedActivity)
    assert run.actor is not None
    assert run.actor.actor_id == svc_role.user_id
    assert [user.id for user in page.users] == [svc_role.user_id]


@pytest.mark.anyio
async def test_list_activity_shows_run_views(
    session: AsyncSession, svc_role: Role, fake_executions: _FakeExecutions
) -> None:
    wf_id = await _new_workflow(session, svc_role)
    exec_id = f"{wf_id.short()}:exec-{uuid.uuid4().hex}"
    await WorkflowEventsService(session, role=svc_role).record_run_viewed(
        wf_id, exec_id
    )
    await session.commit()

    page = await WorkflowActivityService(session, role=svc_role).list_activity(
        wf_id, PageParams()
    )
    [viewed] = page.items
    assert isinstance(viewed, RunViewedActivity)
    assert viewed.wf_exec_id == exec_id
    assert viewed.actor is not None
    assert viewed.actor.actor_id == svc_role.user_id


def _run(
    start_time: datetime,
    close_time: datetime | None,
    run_id: str,
    *,
    search_attributes: TypedSearchAttributes | None = None,
    user: uuid.UUID | None = None,
) -> WorkflowExecution:
    """A run, open when ``close_time`` is None."""
    if user is not None:
        search_attributes = TypedSearchAttributes(
            [
                TemporalSearchAttr.TRIGGERED_BY_USER_ID.create_pair(str(user)),
                TriggerType.MANUAL.to_temporal_search_attr_pair(),
            ]
        )
    return WorkflowExecution(
        close_time=close_time,
        execution_time=None,
        history_length=0,
        id=f"wf-x:exec-{run_id}",
        namespace="default",
        parent_id=None,
        parent_run_id=None,
        root_id=None,
        root_run_id=None,
        raw_info=WorkflowExecutionInfo(),
        run_id=run_id,
        search_attributes={},
        start_time=start_time,
        status=(
            WorkflowExecutionStatus.RUNNING
            if close_time is None
            else WorkflowExecutionStatus.COMPLETED
        ),
        task_queue="test",
        typed_search_attributes=search_attributes
        or TypedSearchAttributes([TriggerType.WEBHOOK.to_temporal_search_attr_pair()]),
        workflow_type="DSLWorkflow",
        _context_free_data_converter=DataConverter.default,
    )


class _FakeExecutions:
    """Temporal visibility: open runs first, then close time descending.

    Pages hold one run, so ``pages_read`` counts runs scanned.
    """

    def __init__(self) -> None:
        self.runs: list[WorkflowExecution] = []
        self.pages_read = 0

    def set_runs(self, runs: list[WorkflowExecution]) -> None:
        self.runs = sorted(
            runs,
            key=lambda run: (
                run.close_time is None,
                run.close_time or datetime.min.replace(tzinfo=UTC),
                run.start_time,
            ),
            reverse=True,
        )

    async def list_executions_paginated(
        self,
        *,
        pagination: CursorPaginationParams,
        workflow_id: WorkflowUUID,
        statuses: set[WorkflowExecutionStatusLiteral] | None = None,
        status_mode: WorkflowExecutionStatusFilterMode = (
            WorkflowExecutionStatusFilterMode.INCLUDE
        ),
        start_time_from: datetime | None = None,
        start_time_to: datetime | None = None,
    ) -> WorkflowExecutionsPage:
        # Visibility queries compare against whole seconds.
        matching = [
            run
            for run in self.runs
            if (
                statuses is None
                or (run.status is not None and run.status.name in statuses)
                == (status_mode == WorkflowExecutionStatusFilterMode.INCLUDE)
            )
            and (
                start_time_from is None
                or run.start_time >= start_time_from.replace(microsecond=0)
            )
            and (
                start_time_to is None
                or run.start_time <= start_time_to.replace(microsecond=0)
            )
        ]
        offset = int(pagination.cursor or 0)
        page = matching[offset : offset + 1]
        self.pages_read += 1
        has_more = offset + 1 < len(matching)
        return WorkflowExecutionsPage(
            items=page,
            next_cursor=str(offset + 1) if has_more else None,
            prev_cursor=None,
            has_more=has_more,
            has_previous=False,
        )


@pytest.fixture
def fake_executions(monkeypatch: pytest.MonkeyPatch) -> _FakeExecutions:
    fake = _FakeExecutions()

    async def _connect(*, role: Role) -> _FakeExecutions:
        return fake

    monkeypatch.setattr(
        activity_module.WorkflowExecutionsService, "connect", staticmethod(_connect)
    )
    return fake


async def _new_workflow(session: AsyncSession, role: Role) -> WorkflowUUID:
    """A workflow whose created event is moved out of the activity window."""
    wf_id = await _create_workflow(session, role, title="Paging test")
    for event in await _events(session, wf_id):
        event.created_at = datetime.now(UTC) - timedelta(days=30)
    await session.commit()
    return wf_id


def _add_published(
    session: AsyncSession,
    role: Role,
    workflow_id: WorkflowUUID,
    version: int,
    created_at: datetime,
) -> None:
    session.add(
        WorkflowEvent(
            workspace_id=role.workspace_id,
            workflow_id=workflow_id,
            type=WorkflowEventType.WORKFLOW_PUBLISHED,
            data={"version": version},
            created_at=created_at,
        )
    )


def _label(item: WorkflowActivityRead) -> str:
    if isinstance(item, WorkflowPublishedActivity):
        return f"v{item.version}"
    assert isinstance(item, RunStartedActivity)
    return item.wf_exec_id.removeprefix("wf-x:exec-")


async def _read_all(
    service: WorkflowActivityService, workflow_id: WorkflowUUID, limit: int
) -> list[str]:
    labels: list[str] = []
    cursor: str | None = None
    while True:
        page = await service.list_activity(
            workflow_id, PageParams(limit=limit, cursor=cursor)
        )
        assert len(page.items) <= limit
        labels.extend(_label(item) for item in page.items)
        if not page.has_more:
            assert page.next_cursor is None
            return labels
        cursor = page.next_cursor


@pytest.mark.anyio
async def test_list_activity_pages_merged_feed_with_ties(
    session: AsyncSession, svc_role: Role, fake_executions: _FakeExecutions
) -> None:
    wf_id = await _new_workflow(session, svc_role)
    base = datetime.now(UTC).replace(microsecond=500_000) - timedelta(hours=1)
    # Two events and a run share one instant; events sort first, newest write first.
    _add_published(session, svc_role, wf_id, 1, base)
    await session.flush()
    _add_published(session, svc_role, wf_id, 2, base)
    _add_published(session, svc_role, wf_id, 3, base - timedelta(minutes=5))
    await session.commit()
    fake_executions.set_runs(
        [
            _run(base, base + timedelta(seconds=1), "tie"),
            # Closed last but started first: Temporal lists it first.
            _run(base - timedelta(minutes=10), base + timedelta(hours=1), "long"),
            _run(base - timedelta(minutes=2), None, "open"),
            # Same whole second as the "tie" cursor, so it needs the rounded bound.
            _run(base - timedelta(milliseconds=300), base, "same-second"),
        ]
    )

    expected = ["v2", "v1", "tie", "same-second", "open", "v3", "long"]
    service = WorkflowActivityService(session, role=svc_role)
    for limit in (1, 2, 3, len(expected)):
        assert await _read_all(service, wf_id, limit) == expected


@pytest.mark.anyio
async def test_list_activity_stops_scanning_older_runs(
    session: AsyncSession, svc_role: Role, fake_executions: _FakeExecutions
) -> None:
    wf_id = await _new_workflow(session, svc_role)
    now = datetime.now(UTC)
    fake_executions.set_runs(
        [
            _run(now - timedelta(hours=hour), now - timedelta(hours=hour), str(hour))
            for hour in range(1, 21)
        ]
    )

    service = WorkflowActivityService(session, role=svc_role)
    page = await service.list_activity(wf_id, PageParams(limit=2))

    assert [_label(item) for item in page.items] == ["1", "2"]
    assert page.has_more is True
    # One empty open-runs page, then closed runs 1-3 fill the limit of 3 and
    # run 4 closed before run 3 started, so scanning stops there.
    assert fake_executions.pages_read == 5


@pytest.mark.anyio
async def test_list_activity_bounds_open_run_scan(
    session: AsyncSession, svc_role: Role, fake_executions: _FakeExecutions
) -> None:
    wf_id = await _new_workflow(session, svc_role)
    now = datetime.now(UTC)
    fake_executions.set_runs(
        [_run(now - timedelta(hours=hour), None, str(hour)) for hour in range(1, 21)]
    )

    service = WorkflowActivityService(session, role=svc_role)
    page = await service.list_activity(wf_id, PageParams(limit=2))

    assert [_label(item) for item in page.items] == ["1", "2"]
    assert page.has_more is True
    # Open runs 1-3 fill the limit of 3 and run 4 started before run 3, so
    # scanning stops there, then one empty closed-runs page.
    assert fake_executions.pages_read == 5


@pytest.mark.anyio
async def test_list_activity_reads_past_open_run_start_time_tie(
    session: AsyncSession, svc_role: Role, fake_executions: _FakeExecutions
) -> None:
    wf_id = await _new_workflow(session, svc_role)
    start = datetime.now(UTC) - timedelta(hours=1)
    # SQL visibility lists start-time ties by ascending run ID.
    fake_executions.set_runs([_run(start, None, run_id) for run_id in "abc"])

    service = WorkflowActivityService(session, role=svc_role)
    for limit in (1, 2, 3):
        assert await _read_all(service, wf_id, limit) == ["c", "b", "a"]


@pytest.mark.anyio
async def test_list_activity_ends_at_window(
    session: AsyncSession, svc_role: Role, fake_executions: _FakeExecutions
) -> None:
    wf_id = await _new_workflow(session, svc_role)
    now = datetime.now(UTC)
    _add_published(session, svc_role, wf_id, 1, now - timedelta(days=1))
    _add_published(session, svc_role, wf_id, 2, now - timedelta(days=8))
    await session.commit()
    fake_executions.set_runs(
        [
            _run(now - timedelta(days=2), now - timedelta(days=2), "recent"),
            _run(now - timedelta(days=9), now - timedelta(days=9), "old"),
        ]
    )

    service = WorkflowActivityService(session, role=svc_role)
    assert await _read_all(service, wf_id, 1) == ["v1", "recent"]


@pytest.mark.anyio
async def test_list_activity_empty_for_unknown_workflow(
    session: AsyncSession, svc_role: Role, fake_executions: _FakeExecutions
) -> None:
    service = WorkflowActivityService(session, role=svc_role)
    page = await service.list_activity(WorkflowUUID.new_uuid4(), PageParams())

    assert page.items == []
    assert page.users == []
    assert page.has_more is False
    assert page.next_cursor is None


@pytest.mark.anyio
async def test_list_activity_rejects_bad_cursors(
    session: AsyncSession, svc_role: Role, fake_executions: _FakeExecutions
) -> None:
    wf_id = await _new_workflow(session, svc_role)
    other_id = await _new_workflow(session, svc_role)
    now = datetime.now(UTC)
    _add_published(session, svc_role, other_id, 1, now - timedelta(minutes=2))
    _add_published(session, svc_role, other_id, 2, now - timedelta(minutes=1))
    await session.commit()
    service = WorkflowActivityService(session, role=svc_role)
    other_page = await service.list_activity(other_id, PageParams(limit=1))
    assert other_page.next_cursor is not None

    def cursor_at(created_at: datetime) -> str:
        return _encode_cursor(
            _RunCursor(workflow_id=wf_id, created_at=created_at, run_id="x")
        )

    # Rounding or UTC conversion of either extreme would overflow.
    future = cursor_at(datetime.fromisoformat("9999-12-31T23:59:59.5+00:00"))
    ancient = cursor_at(datetime.fromisoformat("0001-01-01T00:00:00.5+05:00"))
    pages_read = fake_executions.pages_read
    # Stored events are referenced by public ID, not the shared sequence.
    assert '"seq"' not in base64.urlsafe_b64decode(other_page.next_cursor).decode()
    unknown_event = _encode_cursor(
        _EventCursor(workflow_id=wf_id, created_at=now, event_id=uuid.uuid4())
    )
    # A cursor names an event or a run, never both.
    both = base64.urlsafe_b64encode(
        orjson.dumps(
            {
                "kind": "run",
                "workflow_id": str(wf_id),
                "created_at": now.isoformat(),
                "run_id": "x",
                "event_id": str(uuid.uuid4()),
            }
        )
    ).decode()
    for cursor in (
        "not-a-cursor",
        other_page.next_cursor,
        future,
        unknown_event,
        both,
    ):
        with pytest.raises(PaginationError):
            await service.list_activity(wf_id, PageParams(cursor=cursor))
    # A cursor the sliding window has passed ends the feed.
    for cursor in (ancient, cursor_at(now - timedelta(days=8))):
        page = await service.list_activity(wf_id, PageParams(cursor=cursor))
        assert page.items == [] and page.has_more is False
    assert fake_executions.pages_read == pages_read
