"""Workflow activity: stored events, run-view dedupe, and run merging."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.common import TypedSearchAttributes

from tracecat.auth.types import Role
from tracecat.db.models import WorkflowDefinition, WorkflowEvent
from tracecat.exceptions import TracecatNotFoundError
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.mcp.schemas import WorkflowEditDocument
from tracecat.workflow.actions.schemas import ActionCreate, ActionUpdate
from tracecat.workflow.actions.service import WorkflowActionService
from tracecat.workflow.events import service as events_service
from tracecat.workflow.events.activity import (
    WorkflowActivityService,
    _run_started_activity,
)
from tracecat.workflow.events.enums import WorkflowEventType, WorkflowUpdateSection
from tracecat.workflow.events.schemas import (
    RunStartedActivity,
    WorkflowUpdatedActivity,
)
from tracecat.workflow.events.service import (
    WorkflowEventsService,
    workflow_update_sections,
)
from tracecat.workflow.executions.enums import TemporalSearchAttr, TriggerType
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


@pytest.mark.anyio
async def test_get_activity_merges_runs_newest_first(
    session: AsyncSession, svc_role: Role
) -> None:
    mgmt = WorkflowsManagementService(session, role=svc_role)
    workflow = await mgmt.create_workflow(WorkflowCreate(title="Merge test"))
    wf_id = WorkflowUUID.new(workflow.id)
    await mgmt.update_workflow(wf_id, WorkflowUpdate(description="New"))

    run = RunStartedActivity(
        user_id=None,
        created_at=datetime.now(UTC) + timedelta(minutes=1),
        wf_exec_id=f"{wf_id.short()}:exec-{uuid.uuid4().hex}",
        status="COMPLETED",
        trigger_type=TriggerType.WEBHOOK,
    )
    service = WorkflowActivityService(session, role=svc_role)
    with patch.object(
        WorkflowActivityService,
        "_list_recent_runs",
        AsyncMock(return_value=([run], False)),
    ):
        activity = await service.get_activity(wf_id)

    assert [event.type for event in activity.events] == [
        "run_started",
        WorkflowEventType.WORKFLOW_UPDATED,
        WorkflowEventType.WORKFLOW_CREATED,
    ]
    updated = activity.events[1]
    assert isinstance(updated, WorkflowUpdatedActivity)
    assert updated.changed_sections == [WorkflowUpdateSection.METADATA]
    assert activity.events_truncated is False
    assert {user.id for user in activity.users} <= {svc_role.user_id}


def test_run_started_activity_reads_trigger_user() -> None:
    user_id = uuid.uuid4()
    execution = SimpleNamespace(
        id="wf-x:exec-y",
        start_time=datetime.now(UTC),
        close_time=None,
        status=None,
        typed_search_attributes=TypedSearchAttributes(
            [
                TemporalSearchAttr.TRIGGERED_BY_USER_ID.create_pair(str(user_id)),
                TriggerType.MANUAL.to_temporal_search_attr_pair(),
            ]
        ),
    )
    activity = _run_started_activity(execution)  # pyright: ignore[reportArgumentType]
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
async def test_get_activity_bounds_stored_events(
    session: AsyncSession, svc_role: Role, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgmt = WorkflowsManagementService(session, role=svc_role)
    workflow = await mgmt.create_workflow(WorkflowCreate(title="Bound test"))
    wf_id = WorkflowUUID.new(workflow.id)
    await mgmt.update_workflow(wf_id, WorkflowUpdate(description="New"))
    monkeypatch.setattr(events_service, "MAX_ACTIVITY_ITEMS", 1)

    service = WorkflowActivityService(session, role=svc_role)
    with patch.object(
        WorkflowActivityService,
        "_list_recent_runs",
        AsyncMock(return_value=([], False)),
    ):
        activity = await service.get_activity(wf_id)

    assert [event.type for event in activity.events] == [
        WorkflowEventType.WORKFLOW_UPDATED
    ]
    assert activity.events_truncated is True


@pytest.mark.anyio
async def test_get_activity_raises_for_unknown_workflow(
    session: AsyncSession, svc_role: Role
) -> None:
    service = WorkflowActivityService(session, role=svc_role)
    with pytest.raises(TracecatNotFoundError):
        await service.get_activity(WorkflowUUID.new_uuid4())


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
