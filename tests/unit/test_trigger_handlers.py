"""Unit tests for the per-kind trigger handler registry and contract."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from tracecat.auth.types import Role
from tracecat.cases.triggers.types import AGENT_CASE_EVENT_NOTICE
from tracecat.identifiers.schedules import ScheduleUUID
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.pagination import CursorPaginationParams
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.enums import (
    EventSourceKind,
    TableTriggerOperation,
    TriggerKind,
    TriggerStatus,
)
from tracecat.triggers.handlers import (
    ENTITLEMENT_BY_TRIGGER_KIND,
    TRIGGER_HANDLERS,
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
from tracecat.triggers.start import AGENT_EVENT_NOTICE, AGENT_TABLE_ROW_NOTICE
from tracecat.workflow.executions.enums import TriggerType

pytestmark = pytest.mark.anyio


def test_every_trigger_kind_has_a_registered_handler() -> None:
    assert set(TRIGGER_HANDLERS) == set(TriggerKind)
    for kind in TriggerKind:
        handler = get_handler(kind)
        assert handler.kind is kind


def test_handler_static_metadata_matches_each_kind() -> None:
    expected = {
        TriggerKind.OBJECT_STORAGE: (
            Entitlement.OBJECT_TRIGGERS,
            None,
            frozenset({EventSourceKind.AWS_SNS}),
            False,
            TriggerType.OBJECT_STORAGE,
            AGENT_EVENT_NOTICE,
        ),
        TriggerKind.SCHEDULE: (
            None,
            "schedule:read",
            frozenset(),
            True,
            TriggerType.SCHEDULED,
            None,
        ),
        TriggerKind.WEBHOOK: (
            None,
            "workflow:read",
            frozenset(),
            True,
            TriggerType.WEBHOOK,
            None,
        ),
        TriggerKind.CASE_TRIGGER: (
            Entitlement.CASE_ADDONS,
            "workflow:read",
            frozenset(),
            False,
            TriggerType.CASE,
            AGENT_CASE_EVENT_NOTICE,
        ),
        TriggerKind.TABLE: (
            Entitlement.TABLE_TRIGGERS,
            "table:read",
            frozenset(),
            False,
            TriggerType.TABLE,
            AGENT_TABLE_ROW_NOTICE,
        ),
    }
    for kind, (
        entitlement,
        read_scope,
        source_kinds,
        has_fixed_target,
        trigger_type,
        agent_notice,
    ) in expected.items():
        handler = get_handler(kind)
        assert handler.entitlement is entitlement
        assert handler.read_scope == read_scope
        assert handler.source_kinds == source_kinds
        # Fixed always, or fixed until the plan has ``trigger_targets``.
        fixed = (
            handler.fixed_target_message is not None
            or handler.targets_locked_message is not None
        )
        assert fixed is has_fixed_target
        # A schedule's targets are fixed only without the plan feature.
        locked_only = kind is TriggerKind.SCHEDULE
        assert (handler.targets_locked_message is not None) is locked_only
        if locked_only:
            assert handler.fixed_target_message is None
        assert handler.trigger_type is trigger_type
        assert handler.agent_event_notice == agent_notice

    assert ENTITLEMENT_BY_TRIGGER_KIND == {
        kind: get_handler(kind).entitlement for kind in TriggerKind
    }


def test_source_filter_only_applies_to_source_backed_kinds() -> None:
    source_id = uuid.uuid4()
    for kind in TriggerKind:
        predicate = get_handler(kind).source_filter(source_id)
        if kind is TriggerKind.OBJECT_STORAGE:
            assert predicate is not None
            compiled = predicate.compile()
            assert "object_storage_trigger.source_id" in str(compiled)
            assert source_id in compiled.params.values()
        else:
            assert predicate is None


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
        TriggerKind.WEBHOOK,
        TriggerKind.CASE_TRIGGER,
    ):
        assert await get_handler(kind).match_outbox_rows(session, [1, 2, 3]) == {}
    for kind in (TriggerKind.OBJECT_STORAGE, TriggerKind.TABLE):
        assert await get_handler(kind).match_outbox_rows(session, []) == {}
    session.execute.assert_not_called()


async def test_non_object_storage_handlers_return_empty_stopped_events() -> None:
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
        TriggerKind.WEBHOOK: WebhookTriggerConfigRead(
            kind=TriggerKind.WEBHOOK,
            workflow_id=wf_id,
            webhook_id=uuid.uuid4(),
            methods=["POST"],
            allowlisted_cidrs=[],
            include_headers=False,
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
