"""Unit tests for the per-kind trigger handler registry and contract."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from tracecat.auth.types import Role
from tracecat.identifiers.schedules import ScheduleUUID
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.pagination import CursorPaginationParams
from tracecat.triggers.enums import (
    TableTriggerOperation,
    TriggerKind,
    TriggerStatus,
)
from tracecat.triggers.handlers import (
    HandlerContext,
    RunsQueryFilter,
    get_handler,
)
from tracecat.triggers.schemas import (
    CaseEventTriggerConfigRead,
    ObjectStorageTriggerConfigRead,
    ScheduleTriggerConfigRead,
    TableTriggerConfigRead,
    TriggerConfigRead,
    TriggerRead,
    WebhookTriggerConfigRead,
)

pytestmark = pytest.mark.anyio


def test_runs_query_filter_specializes_schedules_only() -> None:
    wf_id = WorkflowUUID.new_uuid4()
    sched_id = ScheduleUUID.new_uuid4()
    configs: dict[TriggerKind, TriggerConfigRead] = {
        TriggerKind.OBJECT_STORAGE: ObjectStorageTriggerConfigRead(
            kind=TriggerKind.OBJECT_STORAGE,
            source_id=uuid.uuid4(),
            key_prefix="",
            source_name="Uploads",
        ),
        TriggerKind.SCHEDULE: ScheduleTriggerConfigRead(
            kind=TriggerKind.SCHEDULE,
            workflow_id=wf_id,
            schedule_id=sched_id,
            cron="0 * * * *",
        ),
        TriggerKind.WEBHOOK: WebhookTriggerConfigRead(
            kind=TriggerKind.WEBHOOK,
            workflow_id=wf_id,
            webhook_id=uuid.uuid4(),
            methods=["POST"],
            allowlisted_cidrs=[],
            include_headers=False,
            awaitable=True,
            url="https://example.test/webhooks/abc",
            api_key=None,
        ),
        TriggerKind.CASE_TRIGGER: CaseEventTriggerConfigRead(
            kind=TriggerKind.CASE_TRIGGER,
            workflow_id=wf_id,
            case_trigger_id=uuid.uuid4(),
            event_types=[],
            tag_filters=[],
        ),
        TriggerKind.TABLE: TableTriggerConfigRead(
            kind=TriggerKind.TABLE,
            table_id=uuid.uuid4(),
            table_name="alerts",
            operations=[TableTriggerOperation.INSERT],
            filter=None,
            filter_error=None,
        ),
    }

    assert get_handler(TriggerKind.SCHEDULE).runs_query_filter(
        configs[TriggerKind.SCHEDULE]
    ) == RunsQueryFilter(
        scheduled_by=sched_id,
        workflows_only=True,
        allow_missing_search_attr=False,
    )
    for kind, config in configs.items():
        if kind is TriggerKind.SCHEDULE:
            continue
        assert get_handler(kind).runs_query_filter(config) == RunsQueryFilter()


async def test_non_outbox_handlers_skip_db_for_outbox_matching() -> None:
    session = AsyncMock()
    for kind in (
        TriggerKind.SCHEDULE,
        TriggerKind.CASE_TRIGGER,
    ):
        assert await get_handler(kind).match_outbox_rows(session, [1, 2, 3]) == {}
    for kind in (TriggerKind.OBJECT_STORAGE, TriggerKind.TABLE, TriggerKind.WEBHOOK):
        assert await get_handler(kind).match_outbox_rows(session, []) == {}
    session.execute.assert_not_called()


async def test_handlers_without_an_outbox_return_empty_stopped_events() -> None:
    now = datetime.now(UTC)
    wf_id = WorkflowUUID.new_uuid4()
    session = AsyncMock()
    workspace_id = uuid.uuid4()
    ctx = HandlerContext(
        session=session,
        role=Role(
            type="service",
            workspace_id=workspace_id,
            organization_id=uuid.uuid4(),
            user_id=None,
            service_id="tracecat-api",
        ),
        workspace_id=workspace_id,
    )
    sample_configs: dict[TriggerKind, TriggerConfigRead] = {
        TriggerKind.SCHEDULE: ScheduleTriggerConfigRead(
            kind=TriggerKind.SCHEDULE,
            workflow_id=wf_id,
            schedule_id=ScheduleUUID.new_uuid4(),
            cron="0 * * * *",
        ),
        TriggerKind.CASE_TRIGGER: CaseEventTriggerConfigRead(
            kind=TriggerKind.CASE_TRIGGER,
            workflow_id=wf_id,
            case_trigger_id=uuid.uuid4(),
            event_types=[],
            tag_filters=[],
        ),
        TriggerKind.TABLE: TableTriggerConfigRead(
            kind=TriggerKind.TABLE,
            table_id=uuid.uuid4(),
            table_name="alerts",
            operations=[TableTriggerOperation.INSERT],
            filter=None,
            filter_error=None,
        ),
    }
    for kind, config in sample_configs.items():
        trigger = TriggerRead(
            id=uuid.uuid4(),
            kind=kind,
            name="t",
            status=TriggerStatus.ONLINE,
            config=config,
            bindings=[],
            created_at=now,
            updated_at=now,
        )
        page = await get_handler(kind).list_stopped_events(
            ctx, trigger, CursorPaginationParams(limit=10)
        )
        assert page.items == []
        assert page.next_cursor is None
    session.execute.assert_not_called()
