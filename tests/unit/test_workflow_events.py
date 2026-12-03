"""Workflow activity: stored events, run-view dedupe, and run merging."""

from __future__ import annotations

import base64
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.api.workflow.v1 import WorkflowExecutionInfo
from temporalio.client import WorkflowExecution, WorkflowExecutionStatus
from temporalio.common import TypedSearchAttributes
from temporalio.converter import DataConverter

from tracecat.auth.types import Role
from tracecat.db.models import User, WorkflowDefinition, WorkflowEvent
from tracecat.exceptions import TracecatNotFoundError
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.mcp.schemas import WorkflowEditDocument
from tracecat.pagination import CursorPaginationParams, PageParams, PaginationError
from tracecat.workflow.actions.schemas import ActionCreate, ActionUpdate
from tracecat.workflow.actions.service import WorkflowActionService
from tracecat.workflow.events import activity as activity_module
from tracecat.workflow.events import service as events_service
from tracecat.workflow.events.activity import (
    WorkflowActivityService,
    _ActivityPosition,
    _encode_cursor,
    _run_started_activity,
)
from tracecat.workflow.events.enums import WorkflowEventType, WorkflowUpdateSection
from tracecat.workflow.events.schemas import (
    RunStartedActivity,
    WorkflowActivityRead,
    WorkflowPublishedActivity,
    WorkflowUpdatedActivity,
)
from tracecat.workflow.events.service import (
    WorkflowEventsService,
    workflow_update_sections,
)
from tracecat.workflow.executions.enums import (
    TemporalSearchAttr,
    TriggerType,
    WorkflowExecutionStatusLiteral,
)
from tracecat.workflow.executions.schemas import WorkflowExecutionStatusFilterMode
from tracecat.workflow.executions.service import WorkflowExecutionsPage
from tracecat.workflow.graph.service import WorkflowGraphService
from tracecat.workflow.management.management import WorkflowsManagementService
from tracecat.workflow.management.schemas import (
    GraphOperation,
    GraphOperationType,
    WorkflowCreate,
    WorkflowUpdate,
)

pytestmark = pytest.mark.usefixtures("db")


async def _events(session: AsyncSession, workflow_id: uuid.UUID) -> list[WorkflowEvent]:
    result = await session.execute(
        select(WorkflowEvent)
        .where(WorkflowEvent.workflow_id == workflow_id)
        .order_by(WorkflowEvent.surrogate_id)
    )
    return list(result.scalars().all())


@pytest.mark.anyio
async def test_create_and_update_record_workflow_events(
    session: AsyncSession, svc_role: Role
) -> None:
    mgmt = WorkflowsManagementService(session, role=svc_role)
    workflow = await mgmt.create_workflow(WorkflowCreate(title="Activity test"))
    await mgmt.update_workflow(
        WorkflowUUID.new(workflow.id), WorkflowUpdate(title="Renamed")
    )
    await mgmt.update_workflow(
        WorkflowUUID.new(workflow.id), WorkflowUpdate(title="Renamed")
    )

    events = await _events(session, workflow.id)
    assert [event.type for event in events] == [
        WorkflowEventType.WORKFLOW_CREATED,
        WorkflowEventType.WORKFLOW_UPDATED,
    ]
    assert events[1].data == {"changed_sections": ["metadata"]}
    assert all(event.user_id == svc_role.user_id for event in events)


@pytest.mark.anyio
async def test_record_run_viewed_dedupes_within_window(
    session: AsyncSession, svc_role: Role, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgmt = WorkflowsManagementService(session, role=svc_role)
    workflow = await mgmt.create_workflow(WorkflowCreate(title="View test"))
    wf_id = WorkflowUUID.new(workflow.id)
    exec_id = f"{wf_id.short()}:exec-{uuid.uuid4().hex}"
    other_exec_id = f"{wf_id.short()}:exec-{uuid.uuid4().hex}"

    service = WorkflowEventsService(session, role=svc_role)
    assert await service.record_run_viewed(wf_id, exec_id) is not None
    assert await service.record_run_viewed(wf_id, exec_id) is None
    assert await service.record_run_viewed(wf_id, other_exec_id) is not None
    monkeypatch.setattr(events_service, "RUN_VIEW_EVENT_DEDUP_WINDOW", timedelta(0))
    assert await service.record_run_viewed(wf_id, exec_id) is not None


@pytest.mark.anyio
async def test_record_run_viewed_skips_deleted_workflow(
    session: AsyncSession, svc_role: Role
) -> None:
    wf_id = WorkflowUUID.new_uuid4()
    service = WorkflowEventsService(session, role=svc_role)
    assert (
        await service.record_run_viewed(wf_id, f"{wf_id.short()}:exec-deleted") is None
    )


def test_run_started_activity_reads_trigger_user() -> None:
    user_id = uuid.uuid4()
    execution = _run(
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
    activity = _run_started_activity(execution)
    assert activity.user_id == user_id
    assert activity.trigger_type == TriggerType.MANUAL


@pytest.mark.anyio
async def test_record_workflow_updated_coalesces_and_skips_layout(
    session: AsyncSession, svc_role: Role, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgmt = WorkflowsManagementService(session, role=svc_role)
    workflow = await mgmt.create_workflow(WorkflowCreate(title="Coalesce test"))
    wf_id = WorkflowUUID.new(workflow.id)
    service = WorkflowEventsService(session, role=svc_role)

    assert await service.record_workflow_updated(wf_id, []) is None
    first = await service.record_workflow_updated(
        wf_id, [WorkflowUpdateSection.DEFINITION]
    )
    await session.flush()
    merged = await service.record_workflow_updated(
        wf_id, workflow_update_sections(["title", "layout"])
    )
    await session.commit()

    assert merged is first
    events = await _events(session, workflow.id)
    assert [event.type for event in events] == [
        WorkflowEventType.WORKFLOW_CREATED,
        WorkflowEventType.WORKFLOW_UPDATED,
    ]
    assert events[1].data == {"changed_sections": ["definition", "metadata"]}

    monkeypatch.setattr(events_service, "WORKFLOW_UPDATE_COALESCE_WINDOW", timedelta(0))
    separate = await service.record_workflow_updated(
        wf_id, [WorkflowUpdateSection.METADATA]
    )
    assert separate is not first


@pytest.mark.anyio
async def test_graph_edits_record_workflow_updated(
    session: AsyncSession, svc_role: Role
) -> None:
    mgmt = WorkflowsManagementService(session, role=svc_role)
    workflow = await mgmt.create_workflow(WorkflowCreate(title="Graph test"))
    wf_id = WorkflowUUID.new(workflow.id)
    graph = WorkflowGraphService(session, role=svc_role)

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
    assert [event.type for event in await _events(session, workflow.id)] == [
        WorkflowEventType.WORKFLOW_CREATED
    ]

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
    events = await _events(session, workflow.id)
    assert events[-1].type == WorkflowEventType.WORKFLOW_UPDATED
    assert events[-1].data == {"changed_sections": ["definition"]}


def test_workflow_update_sections_maps_fields_and_sections() -> None:
    assert workflow_update_sections(["title", "description", "expects_order"]) == {
        WorkflowUpdateSection.DEFINITION,
        WorkflowUpdateSection.METADATA,
    }
    assert workflow_update_sections(["layout"]) == set()
    with pytest.raises(KeyError):
        workflow_update_sections(["not_a_field"])


@pytest.mark.parametrize(
    "field",
    [*WorkflowUpdate.model_fields, *WorkflowEditDocument.model_fields],
)
def test_every_workflow_field_maps_to_a_section(field: str) -> None:
    sections = workflow_update_sections([field])
    if field == "layout":
        assert sections == set()
    else:
        assert sections


@pytest.mark.anyio
async def test_action_edits_and_restore_record_definition_update(
    session: AsyncSession, svc_role: Role
) -> None:
    mgmt = WorkflowsManagementService(session, role=svc_role)
    workflow = await mgmt.create_workflow(WorkflowCreate(title="Action edit test"))
    wf_id = WorkflowUUID.new(workflow.id)
    actions_svc = WorkflowActionService(session, role=svc_role)

    action = await actions_svc.create_action(
        ActionCreate(
            workflow_id=wf_id,
            type="core.transform.reshape",
            title="Step 1",
            inputs="value: 1",
        )
    )
    events = await _events(session, workflow.id)
    assert events[-1].type == WorkflowEventType.WORKFLOW_UPDATED
    assert events[-1].data == {"changed_sections": ["definition"]}

    # Position-only updates do not add a new definition event.
    before_count = len(events)
    await actions_svc.update_action(action, ActionUpdate(position_x=50.0))
    assert len(await _events(session, workflow.id)) == before_count

    # Editing inputs/title records a definition update.
    await actions_svc.update_action(action, ActionUpdate(title="Step 1 renamed"))
    events = await _events(session, workflow.id)
    assert events[-1].type == WorkflowEventType.WORKFLOW_UPDATED
    assert events[-1].data == {"changed_sections": ["definition"]}

    # Deleting an action records a definition update.
    await actions_svc.delete_action(action)
    events = await _events(session, workflow.id)
    assert events[-1].type == WorkflowEventType.WORKFLOW_UPDATED
    assert events[-1].data == {"changed_sections": ["definition"]}

    # Restoring a published version records a definition update.
    loaded = await mgmt.get_workflow(wf_id)
    assert loaded is not None
    definition = WorkflowDefinition(
        workspace_id=svc_role.workspace_id,
        workflow_id=workflow.id,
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
    await mgmt.restore_workflow_definition(loaded, definition)
    events = await _events(session, workflow.id)
    assert events[-1].type == WorkflowEventType.WORKFLOW_UPDATED
    assert events[-1].data == {"changed_sections": ["definition"]}


def _run(
    start_time: datetime,
    close_time: datetime | None,
    run_id: str,
    *,
    search_attributes: TypedSearchAttributes | None = None,
) -> WorkflowExecution:
    """A run, open when ``close_time`` is None."""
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
def fake_executions(monkeypatch: pytest.MonkeyPatch):
    fake = _FakeExecutions()

    async def _connect(*, role):
        return fake

    monkeypatch.setattr(
        activity_module.WorkflowExecutionsService, "connect", staticmethod(_connect)
    )
    return fake


async def _new_workflow(session: AsyncSession, role: Role) -> WorkflowUUID:
    """A workflow whose created event is moved out of the activity window."""
    mgmt = WorkflowsManagementService(session, role=role)
    workflow = await mgmt.create_workflow(WorkflowCreate(title="Paging test"))
    for event in await _events(session, workflow.id):
        event.created_at = datetime.now(UTC) - timedelta(days=30)
    await session.commit()
    return WorkflowUUID.new(workflow.id)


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
    # Two events and a run share one instant; events sort first, then by id.
    _add_published(session, svc_role, wf_id, 1, base)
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
async def test_list_activity_empty(
    session: AsyncSession, svc_role: Role, fake_executions: _FakeExecutions
) -> None:
    wf_id = await _new_workflow(session, svc_role)

    service = WorkflowActivityService(session, role=svc_role)
    page = await service.list_activity(wf_id, PageParams())

    assert page.items == []
    assert page.users == []
    assert page.has_more is False
    assert page.next_cursor is None


@pytest.mark.anyio
async def test_list_activity_decodes_updates_and_resolves_users(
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
    mgmt = WorkflowsManagementService(session, role=svc_role)
    workflow = await mgmt.create_workflow(WorkflowCreate(title="Users test"))
    wf_id = WorkflowUUID.new(workflow.id)
    await mgmt.update_workflow(wf_id, WorkflowUpdate(description="New"))

    service = WorkflowActivityService(session, role=svc_role)
    page = await service.list_activity(wf_id, PageParams(limit=1))

    [updated] = page.items
    assert isinstance(updated, WorkflowUpdatedActivity)
    assert updated.changed_sections == [WorkflowUpdateSection.METADATA]
    assert updated.user_id == svc_role.user_id
    assert [user.id for user in page.users] == [svc_role.user_id]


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
            wf_id,
            _ActivityPosition(
                created_at=created_at, is_event=False, event_id=0, run_id="x"
            ),
        )

    # Rounding or UTC conversion of either extreme would overflow.
    future = cursor_at(datetime.fromisoformat("9999-12-31T23:59:59.5+00:00"))
    ancient = cursor_at(datetime.fromisoformat("0001-01-01T00:00:00.5+05:00"))
    pages_read = fake_executions.pages_read
    # Stored events are referenced by public ID, not the shared sequence.
    assert "surrogate" not in base64.urlsafe_b64decode(other_page.next_cursor).decode()
    unknown_event = _encode_cursor(
        wf_id,
        _ActivityPosition(created_at=now, is_event=True, event_id=1, run_id=""),
        event_id=uuid.uuid4(),
    )
    for cursor in ("not-a-cursor", other_page.next_cursor, future, unknown_event):
        with pytest.raises(PaginationError):
            await service.list_activity(wf_id, PageParams(cursor=cursor))
    # A cursor the sliding window has passed ends the feed.
    for cursor in (ancient, cursor_at(now - timedelta(days=8))):
        page = await service.list_activity(wf_id, PageParams(cursor=cursor))
        assert page.items == [] and page.has_more is False
    assert fake_executions.pages_read == pages_read


@pytest.mark.anyio
async def test_list_activity_raises_for_unknown_workflow(
    session: AsyncSession, svc_role: Role
) -> None:
    service = WorkflowActivityService(session, role=svc_role)
    with pytest.raises(TracecatNotFoundError):
        await service.list_activity(WorkflowUUID.new_uuid4(), PageParams())
