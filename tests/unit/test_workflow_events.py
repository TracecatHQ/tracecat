"""Workflow activity: stored events, run-view dedupe, and run merging."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.db.models import WorkflowEvent
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.workflow.events.activity import WorkflowActivityService
from tracecat.workflow.events.enums import WorkflowEventType
from tracecat.workflow.events.schemas import (
    RunStartedActivity,
    WorkflowUpdatedActivity,
)
from tracecat.workflow.events.service import WorkflowEventsService
from tracecat.workflow.management.management import WorkflowsManagementService
from tracecat.workflow.management.schemas import WorkflowCreate, WorkflowUpdate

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
    assert events[1].data == {"changed_fields": ["title"]}
    assert all(event.user_id == svc_role.user_id for event in events)


@pytest.mark.anyio
async def test_record_run_viewed_dedupes_within_window(
    session: AsyncSession, svc_role: Role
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
    assert (
        await service.record_run_viewed(wf_id, exec_id, dedupe_window=timedelta(0))
        is not None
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
        trigger_type="webhook",  # pyright: ignore[reportArgumentType]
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
    assert updated.changed_fields == ["description"]
    assert {user.id for user in activity.users} <= {svc_role.user_id}


def test_run_started_activity_reads_trigger_user() -> None:
    from temporalio.common import TypedSearchAttributes

    from tracecat.workflow.events.activity import _run_started_activity
    from tracecat.workflow.executions.enums import TemporalSearchAttr, TriggerType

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
