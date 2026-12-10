"""Webhooks with wait mode off start every bound Workflow and Agent (ENG-2688).

Real PostgreSQL. Temporal and agent sessions are replaced by mocks that
record each start; the run IDs they receive are what makes starts idempotent.
"""

from __future__ import annotations

import contextlib
import dataclasses
import uuid
from collections.abc import AsyncIterator, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, NumberDataPoint
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.contexts import ctx_role
from tracecat.db.models import (
    AgentPreset,
    EventOutbox,
    Trigger,
    TriggerBinding,
    TriggerDispatchOutcome,
    Webhook,
    Workflow,
    WorkflowDefinition,
    Workspace,
)
from tracecat.dsl.common import DSLInput
from tracecat.exceptions import EntitlementRequired, ScopeDeniedError
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.pagination import CursorPaginationParams
from tracecat.tiers.enums import Entitlement
from tracecat.triggers import dispatch, extensions
from tracecat.triggers import start as trigger_start
from tracecat.triggers.dispatch import MAX_ATTEMPTS, TriggerOutboxDispatcher
from tracecat.triggers.dispatch_types import ClaimedRow, ExtensionTarget, StartOutcome
from tracecat.triggers.enums import (
    TriggerErrorCode,
    TriggerKind,
    TriggerStatus,
    TriggerTargetType,
)
from tracecat.triggers.exceptions import TriggerError
from tracecat.triggers.handlers import webhook as webhook_handler
from tracecat.triggers.handlers.webhook import (
    AGENT_WEBHOOK_NOTICE,
    WebhookEvent,
    WebhookTriggerHandler,
)
from tracecat.triggers.runs.service import TriggerRunsService
from tracecat.triggers.schemas import (
    AgentBindingTarget,
    TriggerBindingCreate,
    TriggerCreate,
    TriggerUpdate,
    WebhookTriggerConfig,
    WebhookTriggerConfigRead,
    WorkflowBindingTarget,
)
from tracecat.triggers.service import TriggersService
from tracecat.triggers.start import (
    build_agent_message,
    trigger_exec_id,
    trigger_run_uuid,
)
from tracecat.webhooks import router as webhook_router_module
from tracecat.webhooks import service as webhook_service
from tracecat.webhooks import targets
from tracecat.webhooks.dependencies import (
    validate_draft_workflow,
    validate_incoming_webhook,
    validate_workflow_definition,
)
from tracecat.webhooks.router import router as webhook_router
from tracecat.webhooks.schemas import WebhookTargetRun, WebhookUpdate
from tracecat.webhooks.targets import start_webhook_targets
from tracecat.workflow.executions.enums import TriggerType

pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.anyio]


# ----- Fixtures -----


@dataclass
class Plan:
    """Whether the test organization has ``trigger_targets``."""

    trigger_targets: bool = False


@pytest.fixture
def plan(monkeypatch: pytest.MonkeyPatch) -> Plan:
    """Every plan feature on, except ``trigger_targets`` until granted.

    Patched where each path reads it: the triggers service, the webhook
    service (wait mode changes) and the webhook handler (event time, 2a).
    """
    state = Plan()

    async def _service_has(_: TriggersService, entitlement: Entitlement) -> bool:
        if entitlement == Entitlement.TRIGGER_TARGETS:
            return state.trigger_targets
        return True

    async def _org_has(_: Any, __: uuid.UUID, entitlement: Entitlement) -> bool:
        if entitlement == Entitlement.TRIGGER_TARGETS:
            return state.trigger_targets
        return True

    monkeypatch.setattr(TriggersService, "has_entitlement", _service_has)
    monkeypatch.setattr(webhook_service, "is_org_entitled", _org_has)
    monkeypatch.setattr(webhook_handler, "is_org_entitled", _org_has)
    return state


@pytest.fixture
def triggers(session: AsyncSession, svc_role: Role) -> TriggersService:
    return TriggersService(session, svc_role)


@pytest.fixture
async def outbox(session: AsyncSession) -> AsyncSession:
    """The test's session, with the outbox emptied inside its transaction."""
    await session.execute(delete(EventOutbox))
    await session.flush()
    return session


@dataclass
class Starts:
    """Recorded starts. ``workflow``/``agent`` are AsyncMocks tests can steer."""

    workflow: AsyncMock = field(default_factory=AsyncMock)
    create_session: AsyncMock = field(default_factory=AsyncMock)
    agent: AsyncMock = field(default_factory=AsyncMock)


@pytest.fixture
def starts(outbox: AsyncSession) -> Iterator[Starts]:
    """Route the request's and the dispatcher's sessions and starts to mocks."""
    recorded = Starts()
    recorded.create_session.return_value = (object(), True)

    @contextlib.asynccontextmanager
    async def _session() -> AsyncIterator[AsyncSession]:
        try:
            yield outbox
        except Exception:
            await outbox.rollback()
            raise

    class _Executions:
        @staticmethod
        async def connect(**_: Any) -> Any:
            return SimpleNamespace(
                create_workflow_execution_wait_for_start=recorded.workflow
            )

    class _Sessions:
        @staticmethod
        @contextlib.asynccontextmanager
        async def with_session(**_: Any) -> AsyncIterator[Any]:
            yield SimpleNamespace(
                get_or_create_session=recorded.create_session,
                start_message=recorded.agent,
            )

    with (
        patch.object(targets, "get_async_session_bypass_rls_context_manager", _session),
        patch.object(targets, "WorkflowExecutionsService", _Executions),
        patch.object(targets, "AgentSessionService", _Sessions),
        patch.object(
            dispatch, "get_async_session_bypass_rls_context_manager", _session
        ),
        patch.object(dispatch, "WorkflowExecutionsService", _Executions),
        patch.object(dispatch, "AgentSessionService", _Sessions),
    ):
        yield recorded


def _definition(expects: dict[str, Any] | None = None) -> dict[str, Any]:
    entrypoint: dict[str, Any] = {"ref": "start"}
    if expects is not None:
        entrypoint["expects"] = expects
    dsl = DSLInput.model_validate(
        {
            "title": "Intake",
            "description": "",
            "entrypoint": entrypoint,
            "actions": [
                {
                    "ref": "start",
                    "action": "core.transform.reshape",
                    "args": {"value": "ok"},
                }
            ],
        }
    )
    return dsl.model_dump(exclude_unset=True)


async def _add_workflow(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    title: str,
    *,
    expects: dict[str, Any] | None = None,
) -> uuid.UUID:
    """A published workflow and its offline webhook."""
    workflow = Workflow(
        workspace_id=workspace_id, title=title, description="", version=1
    )
    session.add(workflow)
    await session.flush()
    session.add_all(
        [
            Webhook(workspace_id=workspace_id, workflow_id=workflow.id),
            WorkflowDefinition(
                workspace_id=workspace_id,
                workflow_id=workflow.id,
                version=1,
                content=_definition(expects),
            ),
        ]
    )
    await session.commit()
    return workflow.id


async def _add_preset(session: AsyncSession, workspace_id: uuid.UUID) -> uuid.UUID:
    preset = AgentPreset(
        workspace_id=workspace_id,
        name="Triage",
        slug=f"triage-{uuid.uuid4().hex[:8]}",
        model_name="m",
        model_provider="p",
    )
    session.add(preset)
    await session.commit()
    return preset.id


def _config(workflow_id: uuid.UUID, **settings: Any) -> WebhookTriggerConfig:
    return WebhookTriggerConfig(
        kind=TriggerKind.WEBHOOK, workflow_id=WorkflowUUID.new(workflow_id), **settings
    )


def _workflow_target(workflow_id: uuid.UUID) -> TriggerBindingCreate:
    return TriggerBindingCreate(
        target=WorkflowBindingTarget(
            type=TriggerTargetType.WORKFLOW, workflow_id=WorkflowUUID.new(workflow_id)
        )
    )


def _agent_target(preset_id: uuid.UUID) -> TriggerBindingCreate:
    return TriggerBindingCreate(
        target=AgentBindingTarget(
            type=TriggerTargetType.AGENT,
            agent_preset_id=preset_id,
            instruction="Triage the alert.",
        )
    )


@dataclass(frozen=True)
class Setup:
    trigger_id: uuid.UUID
    own: uuid.UUID
    own_binding: uuid.UUID
    other: uuid.UUID
    other_binding: uuid.UUID
    preset: uuid.UUID
    agent_binding: uuid.UUID


async def _webhook_with_targets(
    session: AsyncSession, triggers: TriggersService, plan: Plan, **settings: Any
) -> Setup:
    """An online webhook with wait mode off: its workflow, another, and an agent."""
    workspace_id = triggers.workspace_id
    own = await _add_workflow(session, workspace_id, "Intake")
    other = await _add_workflow(session, workspace_id, "Enrich")
    preset = await _add_preset(session, workspace_id)
    plan.trigger_targets = True
    created = await triggers.create_trigger(
        TriggerCreate(
            name="Alerts",
            status=TriggerStatus.ONLINE,
            config=_config(own, awaitable=False, **settings),
        )
    )
    trigger_id = created.id
    [own_binding] = (await triggers.get_trigger(trigger_id)).bindings
    other_binding = await triggers.create_binding(trigger_id, _workflow_target(other))
    other_binding_id = other_binding.id
    agent_binding = await triggers.create_binding(trigger_id, _agent_target(preset))
    return Setup(
        trigger_id=trigger_id,
        own=own,
        own_binding=own_binding.id,
        other=other,
        other_binding=other_binding_id,
        preset=preset,
        agent_binding=agent_binding.id,
    )


async def _config_read(
    triggers: TriggersService, trigger_id: uuid.UUID
) -> WebhookTriggerConfigRead:
    config = (await triggers.get_trigger(trigger_id)).config
    assert isinstance(config, WebhookTriggerConfigRead)
    return config


async def _outbox_rows(session: AsyncSession) -> list[EventOutbox]:
    return list(
        (
            await session.scalars(
                select(EventOutbox)
                .order_by(EventOutbox.id)
                .execution_options(populate_existing=True)
            )
        ).all()
    )


def _target(run: WebhookTargetRun) -> str:
    """Which target a response entry is for: its workflow, or ``agent``."""
    return run.get("wf_id") or "agent"


def _wf(workflow_id: uuid.UUID) -> str:
    return WorkflowUUID.new(workflow_id).short()


# ----- Wait mode and targets -----


async def test_wait_mode_is_on_by_default_and_holds_the_one_target(
    session: AsyncSession, triggers: TriggersService, plan: Plan
) -> None:
    own = await _add_workflow(session, triggers.workspace_id, "Intake")
    other = await _add_workflow(session, triggers.workspace_id, "Enrich")
    created = await triggers.create_trigger(
        TriggerCreate(name="Alerts", config=_config(own))
    )
    trigger_id = created.id
    assert (await _config_read(triggers, trigger_id)).awaitable is True

    # Without the plan feature: refused by the shared seam, as for every kind.
    with pytest.raises(EntitlementRequired):
        await triggers.create_binding(trigger_id, _workflow_target(other))

    # With it, wait mode still holds the webhook to its own workflow.
    plan.trigger_targets = True
    with pytest.raises(TriggerError) as e:
        await triggers.create_binding(trigger_id, _workflow_target(other))
    assert e.value.code is TriggerErrorCode.CONFLICT
    assert "wait mode" in str(e.value)
    bindings = await session.scalars(
        select(TriggerBinding.workflow_id).where(
            TriggerBinding.trigger_id == trigger_id
        )
    )
    assert list(bindings) == [own]


async def test_turning_wait_mode_off_needs_trigger_targets(
    session: AsyncSession, triggers: TriggersService, plan: Plan
) -> None:
    own = await _add_workflow(session, triggers.workspace_id, "Intake")
    created = await triggers.create_trigger(
        TriggerCreate(name="Alerts", config=_config(own))
    )
    trigger_id = created.id

    with pytest.raises(EntitlementRequired) as e:
        await triggers.update_trigger(
            trigger_id, TriggerUpdate(config=_config(own, awaitable=False))
        )
    assert e.value.entitlement == Entitlement.TRIGGER_TARGETS.value
    assert (await _config_read(triggers, trigger_id)).awaitable is True
    # Nor may a new trigger start with it off.
    other = await _add_workflow(session, triggers.workspace_id, "Other")
    with pytest.raises(EntitlementRequired):
        await triggers.create_trigger(
            TriggerCreate(name="Other", config=_config(other, awaitable=False))
        )

    plan.trigger_targets = True
    await triggers.update_trigger(
        trigger_id, TriggerUpdate(config=_config(own, awaitable=False))
    )
    assert (await _config_read(triggers, trigger_id)).awaitable is False
    # Saying the same again changes nothing and needs nothing.
    plan.trigger_targets = False
    await triggers.update_trigger(
        trigger_id, TriggerUpdate(config=_config(own, awaitable=False))
    )


async def test_wait_mode_comes_back_on_only_with_one_target(
    session: AsyncSession, triggers: TriggersService, plan: Plan
) -> None:
    setup = await _webhook_with_targets(session, triggers, plan)

    with pytest.raises(TriggerError) as e:
        await triggers.update_trigger(
            setup.trigger_id, TriggerUpdate(config=_config(setup.own, awaitable=True))
        )
    assert e.value.code is TriggerErrorCode.CONFLICT
    assert (await _config_read(triggers, setup.trigger_id)).awaitable is False

    await triggers.delete_binding(setup.trigger_id, setup.other_binding)
    await triggers.delete_binding(setup.trigger_id, setup.agent_binding)
    # Turning it on needs no plan feature: it narrows what the webhook starts.
    plan.trigger_targets = False
    await triggers.update_trigger(
        setup.trigger_id, TriggerUpdate(config=_config(setup.own, awaitable=True))
    )
    assert (await _config_read(triggers, setup.trigger_id)).awaitable is True


async def test_the_workflow_page_cannot_change_wait_mode(
    session: AsyncSession, svc_role: Role, triggers: TriggersService, plan: Plan
) -> None:
    """Wait mode is set from the Triggers tab only; the panel's update ignores it."""
    plan.trigger_targets = True
    own = await _add_workflow(session, triggers.workspace_id, "Intake")
    webhook = await webhook_service.update_webhook(
        role=svc_role,
        session=session,
        workflow_id=WorkflowUUID.new(own),
        params=WebhookUpdate.model_validate({"status": "online", "awaitable": False}),
    )
    assert webhook.awaitable is True


# ----- The request: decision 3c -----


async def test_a_request_starts_every_target_once_and_leaves_no_row(
    outbox: AsyncSession,
    triggers: TriggersService,
    svc_workspace: Workspace,
    plan: Plan,
    starts: Starts,
) -> None:
    setup = await _webhook_with_targets(outbox, triggers, plan)
    event = WebhookEvent(body={"alert": "disk full"})

    response = await start_webhook_targets(
        workspace_id=svc_workspace.id,
        organization_id=svc_workspace.organization_id,
        trigger_id=setup.trigger_id,
        events=[event],
    )

    assert await _outbox_rows(outbox) == []
    runs = response["runs"]
    assert {_target(run) for run in runs} == {
        _wf(setup.own),
        _wf(setup.other),
        "agent",
    }
    # The caller is outside the workspace: no binding or preset IDs.
    assert all(
        set(run) <= {"target_type", "status", "wf_id", "wf_exec_id", "session_id"}
        for run in runs
    )
    assert {run["status"] for run in runs} == {"started"}
    calls = {
        call.kwargs["wf_id"]: call.kwargs for call in starts.workflow.await_args_list
    }
    assert set(calls) == {WorkflowUUID.new(setup.own), WorkflowUUID.new(setup.other)}
    for call in calls.values():
        assert call["payload"] == {"alert": "disk full"}
        assert call["trigger_type"] is TriggerType.WEBHOOK
        assert call["trigger_id"] == setup.trigger_id
        assert call["trigger_chain"] == [setup.trigger_id]
    # Every reported run ID is the fixed one a retry would derive.
    by_target = {_target(run): run for run in runs}
    own_run = by_target[_wf(setup.own)]
    assert own_run.get("wf_exec_id") == calls[WorkflowUUID.new(setup.own)]["wf_exec_id"]
    (agent_call,) = starts.agent.await_args_list
    (session_call,) = starts.create_session.await_args_list
    agent_run = by_target["agent"]
    assert agent_run.get("session_id") == str(session_call.args[0].id)
    occurrence_key = agent_call.kwargs["request_id"]
    assert session_call.args[0].id == trigger_run_uuid(
        setup.agent_binding, occurrence_key
    )
    assert own_run.get("wf_exec_id") == trigger_exec_id(
        setup.own_binding, occurrence_key, setup.own
    )
    assert agent_call.kwargs["text"] == build_agent_message(
        "Triage the alert.", {"body": {"alert": "disk full"}}, AGENT_WEBHOOK_NOTICE
    )


async def test_headers_reach_workflows_as_today_and_never_agents(
    outbox: AsyncSession,
    triggers: TriggersService,
    svc_workspace: Workspace,
    plan: Plan,
    starts: Starts,
) -> None:
    setup = await _webhook_with_targets(outbox, triggers, plan, include_headers=True)
    event = WebhookEvent(
        body={"alert": "x"},
        headers={"x-signature": "sig-123", "content-type": "application/json"},
        raw_body='{"alert": "x"}',
    )

    await start_webhook_targets(
        workspace_id=svc_workspace.id,
        organization_id=svc_workspace.organization_id,
        trigger_id=setup.trigger_id,
        events=[event],
    )

    for call in starts.workflow.await_args_list:
        # The test workflows declare no input schema, so the raw body goes
        # along, as on today's path.
        assert call.kwargs["payload"] == {
            "status_code": 200,
            "headers": {"x-signature": "sig-123", "content-type": "application/json"},
            "data": {"alert": "x"},
            "raw_body": '{"alert": "x"}',
        }
    (agent_call,) = starts.agent.await_args_list
    assert "sig-123" not in agent_call.kwargs["text"]
    assert "raw_body" not in agent_call.kwargs["text"]


def test_a_workflow_schema_without_raw_body_gets_no_raw_body() -> None:
    """Legacy include_headers schemas forbid unknown fields, as on today's path."""
    event = {"body": 1, "headers": {"a": "b"}, "raw_body": "1"}
    assert webhook_handler.webhook_workflow_payload(event, {"data": {}}) == {
        "status_code": 200,
        "headers": {"a": "b"},
        "data": 1,
    }
    assert webhook_handler.webhook_workflow_payload({"body": [1]}, None) == [1]


async def test_events_start_their_targets_once_each(
    outbox: AsyncSession,
    triggers: TriggersService,
    svc_workspace: Workspace,
    plan: Plan,
    starts: Starts,
) -> None:
    setup = await _webhook_with_targets(outbox, triggers, plan)

    response = await start_webhook_targets(
        workspace_id=svc_workspace.id,
        organization_id=svc_workspace.organization_id,
        trigger_id=setup.trigger_id,
        events=[WebhookEvent(body={"n": 1}), WebhookEvent(body={"n": 2})],
    )

    assert len(response["runs"]) == 6
    exec_ids = {c.kwargs["wf_exec_id"] for c in starts.workflow.await_args_list}
    assert len(exec_ids) == 4
    assert await _outbox_rows(outbox) == []


async def test_a_failed_start_is_queued_and_the_dispatcher_finishes_it(
    outbox: AsyncSession,
    triggers: TriggersService,
    svc_workspace: Workspace,
    plan: Plan,
    starts: Starts,
) -> None:
    setup = await _webhook_with_targets(outbox, triggers, plan)
    other_wf = WorkflowUUID.new(setup.other)

    async def _start(**kwargs: Any) -> None:
        if kwargs["wf_id"] == other_wf:
            raise ConnectionError("temporal unavailable")

    starts.workflow.side_effect = _start

    response = await start_webhook_targets(
        workspace_id=svc_workspace.id,
        organization_id=svc_workspace.organization_id,
        trigger_id=setup.trigger_id,
        events=[WebhookEvent(body={"alert": "x"})],
    )

    status = {_target(run): run["status"] for run in response["runs"]}
    assert status == {
        _wf(setup.own): "started",
        _wf(setup.other): "queued",
        "agent": "started",
    }
    [row] = await _outbox_rows(outbox)
    assert row.attempts == 1
    assert row.last_error is not None and "temporal unavailable" in row.last_error
    # The row keeps the request's lease: the dispatcher waits for it.
    assert (await TriggerOutboxDispatcher().dispatch_batch()).claimed == 0
    first_other_exec_ids = [
        c.kwargs["wf_exec_id"]
        for c in starts.workflow.await_args_list
        if c.kwargs["wf_id"] == other_wf
    ]
    assert len(first_other_exec_ids) == 1

    # Inline outcomes are persisted in the same transaction so the dispatcher
    # retries only the failed target with its original run ID.
    initial_outcomes = {
        outcome.binding_id: outcome.status
        for outcome in (
            await outbox.scalars(
                select(TriggerDispatchOutcome).where(
                    TriggerDispatchOutcome.outbox_id == row.id
                )
            )
        ).all()
    }
    assert initial_outcomes == {
        setup.own_binding: "started",
        setup.other_binding: "retryable_failed",
        setup.agent_binding: "started",
    }

    # Lease runs out; the dispatcher skips already-started targets and retries
    # only the failed workflow with the same wf_exec_id.
    await outbox.execute(
        update(EventOutbox)
        .where(EventOutbox.id == row.id)
        .values(next_attempt_at=func.now() - timedelta(seconds=1))
    )
    await outbox.commit()

    starts.workflow.side_effect = None
    result = await TriggerOutboxDispatcher().dispatch_batch()

    assert (result.claimed, result.delivered) == (1, 1)
    assert await _outbox_rows(outbox) == []
    retried = [c.kwargs["wf_exec_id"] for c in starts.workflow.await_args_list[2:]]
    assert retried == first_other_exec_ids
    # Already-started agent was skipped on retry rather than re-invoked.
    assert len(starts.agent.await_args_list) == 1
    final_outcomes = {
        outcome.binding_id: outcome.status
        for outcome in (
            await outbox.scalars(
                select(TriggerDispatchOutcome).where(
                    TriggerDispatchOutcome.outbox_id == row.id
                )
            )
        ).all()
    }
    assert final_outcomes == {
        setup.own_binding: "started",
        setup.other_binding: "started",
        setup.agent_binding: "started",
    }


async def test_a_stalled_request_finishes_events_the_dispatcher_has_not(
    outbox: AsyncSession,
    triggers: TriggersService,
    svc_workspace: Workspace,
    plan: Plan,
    starts: Starts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Thermos r6: the request stalls past its lease after recording; the
    dispatcher delivers the first event (and deletes its row) before the
    request matches targets. The second event must still start, not be
    deleted unstarted."""
    setup = await _webhook_with_targets(outbox, triggers, plan)
    real_record = targets._record

    async def _record_then_stall(*args: Any) -> list[Any]:
        recorded = await real_record(*args)
        # The lease runs out while the request stalls...
        await outbox.execute(
            update(EventOutbox)
            .where(EventOutbox.id.in_([event.id for event in recorded]))
            .values(next_attempt_at=func.now() - timedelta(seconds=1))
        )
        await outbox.commit()
        leases = dict(
            (
                await outbox.execute(
                    select(EventOutbox.id, EventOutbox.next_attempt_at).where(
                        EventOutbox.id.in_([event.id for event in recorded])
                    )
                )
            )
            .tuples()
            .all()
        )
        # ...and the dispatcher delivers the first event only.
        result = await TriggerOutboxDispatcher().dispatch_batch(limit=1)
        assert result.delivered == 1
        return [
            dataclasses.replace(event, lease_until=leases[event.id])
            for event in recorded
        ]

    monkeypatch.setattr(targets, "_record", _record_then_stall)

    response = await start_webhook_targets(
        workspace_id=svc_workspace.id,
        organization_id=svc_workspace.organization_id,
        trigger_id=setup.trigger_id,
        events=[WebhookEvent(body={"n": 1}), WebhookEvent(body={"n": 2})],
    )

    # Both events reached every target: the dispatcher's three starts for the
    # first, the request's three for each (the first one's rejected again).
    assert len(response["runs"]) == 6
    exec_ids = {c.kwargs["wf_exec_id"] for c in starts.workflow.await_args_list}
    assert len(exec_ids) == 4
    assert await _outbox_rows(outbox) == []


async def test_a_crash_after_the_row_is_written_is_finished_by_the_dispatcher(
    outbox: AsyncSession,
    triggers: TriggersService,
    svc_workspace: Workspace,
    plan: Plan,
    starts: Starts,
) -> None:
    """The request dies after committing its row: the dispatcher starts all."""
    setup = await _webhook_with_targets(outbox, triggers, plan)
    [recorded] = await targets._record(
        outbox,
        svc_workspace.id,
        setup.trigger_id,
        [[WebhookEvent(body={"alert": "x"})]],
    )
    assert starts.workflow.await_count == 0
    await outbox.execute(
        update(EventOutbox)
        .where(EventOutbox.id == recorded.id)
        .values(next_attempt_at=func.now() - timedelta(seconds=1))
    )
    await outbox.commit()

    result = await TriggerOutboxDispatcher().dispatch_batch()

    assert (result.claimed, result.delivered) == (1, 1)
    exec_ids = {c.kwargs["wf_exec_id"] for c in starts.workflow.await_args_list}
    assert exec_ids == {
        trigger_exec_id(setup.own_binding, recorded.occurrence_key, setup.own),
        trigger_exec_id(setup.other_binding, recorded.occurrence_key, setup.other),
    }
    (agent_call,) = starts.agent.await_args_list
    assert agent_call.kwargs["request_id"] == recorded.occurrence_key
    assert agent_call.kwargs["text"] == build_agent_message(
        "Triage the alert.", {"body": {"alert": "x"}}, AGENT_WEBHOOK_NOTICE
    )
    assert await _outbox_rows(outbox) == []


async def test_many_events_are_written_in_chunks(
    outbox: AsyncSession,
    triggers: TriggersService,
    svc_workspace: Workspace,
    plan: Plan,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """More events than one statement holds are all written, in one commit."""
    setup = await _webhook_with_targets(outbox, triggers, plan)
    monkeypatch.setattr(targets, "_INSERT_CHUNK_ROWS", 3)

    recorded = await targets._record(
        outbox,
        svc_workspace.id,
        setup.trigger_id,
        targets._insert_chunks([WebhookEvent(body={"n": n}) for n in range(7)]),
    )

    assert [
        webhook_handler.load_webhook_event(event.payload)["body"]["n"]
        for event in recorded
    ] == list(range(7))
    assert len({event.occurrence_key for event in recorded}) == 7
    assert len(await _outbox_rows(outbox)) == 7


def test_insert_chunks_bound_rows_and_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(targets, "_INSERT_CHUNK_BYTES", 100)
    big = WebhookEvent(body=None, headers={}, raw_body="x" * 80)
    chunks = targets._insert_chunks([big, big, big])
    assert [len(chunk) for chunk in chunks] == [1, 1, 1]
    monkeypatch.setattr(targets, "_INSERT_CHUNK_BYTES", 10_000)
    monkeypatch.setattr(targets, "_INSERT_CHUNK_ROWS", 2)
    assert [len(c) for c in targets._insert_chunks([big] * 5)] == [2, 2, 1]


async def test_a_request_too_large_to_queue_is_refused_whole(
    outbox: AsyncSession,
    triggers: TriggersService,
    svc_workspace: Workspace,
    plan: Plan,
    starts: Starts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup = await _webhook_with_targets(outbox, triggers, plan)
    monkeypatch.setattr(targets, "MAX_REQUEST_EVENT_BYTES", 1_000)
    event = WebhookEvent(body=None, headers={}, raw_body="x" * 400)

    with pytest.raises(targets.WebhookEventsTooLargeError):
        await start_webhook_targets(
            workspace_id=svc_workspace.id,
            organization_id=svc_workspace.organization_id,
            trigger_id=setup.trigger_id,
            events=[event, event, event],
        )

    assert await _outbox_rows(outbox) == []
    assert starts.workflow.await_count == 0


def test_request_limits_count_events_and_event_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(targets, "MAX_REQUEST_EVENTS", 2)
    small = WebhookEvent(body={"n": 1})
    assert len(targets._insert_chunks([small, small])) == 1
    with pytest.raises(targets.WebhookEventsTooLargeError):
        targets._insert_chunks([small, small, small])
    monkeypatch.setattr(targets, "MAX_EVENT_BYTES", 50)
    with pytest.raises(targets.WebhookEventsTooLargeError):
        targets._insert_chunks([WebhookEvent(body="x" * 60)])


async def test_targets_are_matched_once_per_request(
    outbox: AsyncSession,
    triggers: TriggersService,
    svc_workspace: Workspace,
    plan: Plan,
    starts: Starts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every event of a request shares one match, so nothing grows with N x M."""
    setup = await _webhook_with_targets(outbox, triggers, plan)
    calls: list[uuid.UUID] = []
    real_match = WebhookTriggerHandler.match_trigger_targets

    async def _match(
        self: Any, session: Any, workspace_id: uuid.UUID, trigger_id: uuid.UUID
    ) -> Any:
        calls.append(trigger_id)
        return await real_match(self, session, workspace_id, trigger_id)

    async def _no_row_match(*_: Any) -> Any:
        raise AssertionError("the request matches by trigger, not by row")

    monkeypatch.setattr(WebhookTriggerHandler, "match_trigger_targets", _match)
    monkeypatch.setattr(WebhookTriggerHandler, "match_outbox_rows", _no_row_match)

    response = await start_webhook_targets(
        workspace_id=svc_workspace.id,
        organization_id=svc_workspace.organization_id,
        trigger_id=setup.trigger_id,
        events=[WebhookEvent(body={"n": n}) for n in range(5)],
    )

    assert calls == [setup.trigger_id]
    assert len(response["runs"]) == 15
    assert len({c.kwargs["wf_exec_id"] for c in starts.workflow.await_args_list}) == 10


async def test_the_workflow_page_turns_a_webhook_on_only_with_the_right_to_run_its_targets(
    session: AsyncSession, svc_role: Role, triggers: TriggersService, plan: Plan
) -> None:
    """As the Triggers tab: turning it on makes its online agent target live."""
    setup = await _webhook_with_targets(session, triggers, plan)
    await triggers.update_trigger(
        setup.trigger_id, TriggerUpdate(status=TriggerStatus.OFFLINE)
    )
    no_agent = svc_role.model_copy(
        update={"scopes": frozenset(svc_role.scopes or ()) - {"agent:execute"}}
    )

    with pytest.raises(ScopeDeniedError):
        await webhook_service.update_webhook(
            role=no_agent,
            session=session,
            workflow_id=WorkflowUUID.new(setup.own),
            params=WebhookUpdate.model_validate({"status": "online"}),
        )

    webhook = await webhook_service.update_webhook(
        role=svc_role,
        session=session,
        workflow_id=WorkflowUUID.new(setup.own),
        params=WebhookUpdate.model_validate({"status": "online"}),
    )
    assert webhook.status == "online"

    # Opening an online webhook to more requests needs the same right.
    with pytest.raises(ScopeDeniedError):
        await webhook_service.update_webhook(
            role=no_agent,
            session=session,
            workflow_id=WorkflowUUID.new(setup.own),
            params=WebhookUpdate.model_validate({"allowlisted_cidrs": []}),
        )


async def test_a_body_with_an_escaped_nul_is_queued_and_started(
    outbox: AsyncSession,
    triggers: TriggersService,
    svc_workspace: Workspace,
    plan: Plan,
    starts: Starts,
) -> None:
    """JSONB refuses \\u0000; the stored JSON text keeps it, as runs get it today."""
    setup = await _webhook_with_targets(outbox, triggers, plan)
    starts.workflow.side_effect = ConnectionError("down")

    await start_webhook_targets(
        workspace_id=svc_workspace.id,
        organization_id=svc_workspace.organization_id,
        trigger_id=setup.trigger_id,
        events=[WebhookEvent(body={"value": "a\x00b"})],
    )

    [row] = await _outbox_rows(outbox)
    assert webhook_handler.load_webhook_event(row.payload) == {
        "body": {"value": "a\x00b"}
    }
    for call in starts.workflow.await_args_list:
        assert call.kwargs["payload"] == {"value": "a\x00b"}


async def test_an_agent_message_too_large_to_start_is_dropped(
    outbox: AsyncSession,
    triggers: TriggersService,
    svc_workspace: Workspace,
    plan: Plan,
    starts: Starts,
) -> None:
    """Escaping can grow a body past Temporal's limit: drop the agent, not retry."""
    setup = await _webhook_with_targets(outbox, triggers, plan)

    response = await start_webhook_targets(
        workspace_id=svc_workspace.id,
        organization_id=svc_workspace.organization_id,
        trigger_id=setup.trigger_id,
        events=[WebhookEvent(body={"text": "<" * 200_000})],
    )

    assert {_target(run): run["status"] for run in response["runs"]} == {
        _wf(setup.own): "started",
        _wf(setup.other): "started",
        "agent": "dropped",
    }
    assert starts.agent.await_count == 0
    assert await _outbox_rows(outbox) == []


async def test_a_resent_request_is_a_new_event(
    outbox: AsyncSession,
    triggers: TriggersService,
    svc_workspace: Workspace,
    plan: Plan,
    starts: Starts,
) -> None:
    """A request has no identity: sent twice, its targets run twice, as today."""
    setup = await _webhook_with_targets(outbox, triggers, plan)
    for _ in range(2):
        await start_webhook_targets(
            workspace_id=svc_workspace.id,
            organization_id=svc_workspace.organization_id,
            trigger_id=setup.trigger_id,
            events=[WebhookEvent(body={"alert": "x"})],
        )
    exec_ids = [c.kwargs["wf_exec_id"] for c in starts.workflow.await_args_list]
    assert len(exec_ids) == len(set(exec_ids)) == 4


async def test_without_trigger_targets_only_the_own_workflow_starts(
    outbox: AsyncSession,
    triggers: TriggersService,
    svc_workspace: Workspace,
    plan: Plan,
    starts: Starts,
) -> None:
    """Decision 2a: the plan feature lapsed; other targets are skipped."""
    setup = await _webhook_with_targets(outbox, triggers, plan)
    plan.trigger_targets = False

    response = await start_webhook_targets(
        workspace_id=svc_workspace.id,
        organization_id=svc_workspace.organization_id,
        trigger_id=setup.trigger_id,
        events=[WebhookEvent(body={"alert": "x"})],
    )

    assert [_target(run) for run in response["runs"]] == [_wf(setup.own)]
    (call,) = starts.workflow.await_args_list
    assert call.kwargs["wf_id"] == WorkflowUUID.new(setup.own)
    assert starts.agent.await_count == 0
    assert await _outbox_rows(outbox) == []


async def test_offline_targets_and_unstartable_ones_are_skipped(
    outbox: AsyncSession,
    triggers: TriggersService,
    svc_workspace: Workspace,
    plan: Plan,
    starts: Starts,
) -> None:
    setup = await _webhook_with_targets(outbox, triggers, plan)
    await outbox.execute(
        update(TriggerBinding)
        .where(TriggerBinding.id == setup.other_binding)
        .values(status="offline")
    )
    await outbox.execute(
        update(AgentPreset)
        .where(AgentPreset.id == setup.preset)
        .values(deleted_at=func.now())
    )
    await outbox.commit()

    response = await start_webhook_targets(
        workspace_id=svc_workspace.id,
        organization_id=svc_workspace.organization_id,
        trigger_id=setup.trigger_id,
        events=[WebhookEvent(body={"alert": "x"})],
    )

    assert {_target(run): run["status"] for run in response["runs"]} == {
        _wf(setup.own): "started",
        "agent": "dropped",
    }
    assert await _outbox_rows(outbox) == []


async def test_stopped_webhook_events_are_listed_for_their_trigger(
    outbox: AsyncSession,
    triggers: TriggersService,
    svc_role: Role,
    svc_workspace: Workspace,
    plan: Plan,
) -> None:
    setup = await _webhook_with_targets(outbox, triggers, plan)
    outbox.add(
        EventOutbox(
            workspace_id=svc_workspace.id,
            kind=TriggerKind.WEBHOOK.value,
            trigger_id=setup.trigger_id,
            occurrence_key=uuid.uuid4().hex,
            payload={"body": {"token": "secret-value"}},
            attempts=MAX_ATTEMPTS,
            last_error="binding x: failed with secret-value",
        )
    )
    await outbox.flush()
    # Stopped: the column's server default would fill an omitted NULL.
    await outbox.execute(
        update(EventOutbox)
        .where(EventOutbox.trigger_id == setup.trigger_id)
        .values(next_attempt_at=None)
    )
    await outbox.commit()

    page = await TriggerRunsService(outbox, svc_role).list_stopped_events(
        setup.trigger_id, CursorPaginationParams(limit=10)
    )

    (event,) = page.items
    assert event.attempts == MAX_ATTEMPTS
    # The payload is not read back; the error is shown as the start saved it.
    assert event.error == "binding x: failed with secret-value"


async def test_handler_has_no_fixed_target_message() -> None:
    assert WebhookTriggerHandler().fixed_target_message is None


# ----- The route -----


@dataclass
class Route:
    client: TestClient
    awaitable: bool = True
    trigger_id: uuid.UUID = field(default_factory=uuid.uuid4)
    started: AsyncMock = field(default_factory=AsyncMock)
    today: AsyncMock = field(default_factory=AsyncMock)


@pytest.fixture
def route() -> Iterator[Route]:
    """The public webhook routes, with the request checks stubbed out.

    ``validate_incoming_webhook`` is replaced by one that sets what it would
    have read from the webhook row; the starts are mocks.
    """
    app = FastAPI()
    app.include_router(webhook_router)
    state = Route(client=TestClient(app))
    state.started.return_value = {"message": "Webhook targets started", "runs": []}
    state.today.return_value = {
        "message": "Workflow execution created",
        "wf_id": "wf-x",
        "wf_exec_id": "wf-x/exec-y",
    }
    role = Role(
        type="service",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        service_id="tracecat-runner",
    )

    async def _validate(request: Request) -> None:
        request.state.webhook_include_headers = False
        request.state.webhook_trigger_id = state.trigger_id
        request.state.webhook_awaitable = state.awaitable
        ctx_role.set(role)

    class _Executions:
        @staticmethod
        async def connect(**_: Any) -> Any:
            return SimpleNamespace(
                create_workflow_execution_wait_for_start=state.today,
                create_workflow_execution=state.today,
                create_draft_workflow_execution_wait_for_start=state.today,
            )

    app.dependency_overrides[validate_incoming_webhook] = _validate
    app.dependency_overrides[validate_workflow_definition] = lambda: SimpleNamespace(
        content=_definition(), registry_lock=None
    )
    app.dependency_overrides[validate_draft_workflow] = lambda: SimpleNamespace(
        dsl=DSLInput.model_validate(_definition()), registry_lock=None
    )
    with (
        patch.object(webhook_router_module, "start_webhook_targets", state.started),
        patch.object(webhook_router_module, "WorkflowExecutionsService", _Executions),
    ):
        yield state


def _url(suffix: str = "") -> str:
    return f"/webhooks/{WorkflowUUID.new(uuid.uuid4()).short()}/secret{suffix}"


def test_wait_mode_on_keeps_today_s_path(route: Route) -> None:
    response = route.client.post(_url(), json={"alert": "x"})

    assert response.status_code == 200
    assert response.json()["wf_exec_id"] == "wf-x/exec-y"
    route.today.assert_awaited_once()
    route.started.assert_not_awaited()


def test_wait_mode_off_starts_the_targets(route: Route) -> None:
    route.awaitable = False

    response = route.client.post(_url("?echo=true"), json={"alert": "x"})

    assert response.status_code == 200
    assert response.json() == {
        "message": "Webhook targets started",
        "runs": [],
        "payload": {"alert": "x"},
    }
    route.today.assert_not_awaited()
    (call,) = route.started.await_args_list
    assert call.kwargs["trigger_id"] == route.trigger_id
    assert call.kwargs["events"] == [{"body": {"alert": "x"}}]


def test_a_request_too_large_answers_413(route: Route) -> None:
    route.awaitable = False
    route.started.side_effect = targets.WebhookEventsTooLargeError("too big")

    response = route.client.post(_url(), json={"alert": "x"})

    assert response.status_code == 413
    assert "wait mode off" in response.json()["detail"]


def test_wait_mode_off_batches_ndjson_as_today(route: Route) -> None:
    route.awaitable = False

    route.client.post(
        _url(),
        content=b"\n".join(b'{"n": %d}' % n for n in range(1, 10)),
        headers={"content-type": "application/x-ndjson"},
    )

    (call,) = route.started.await_args_list
    # Batches of 8 lines, each a list, as on today's path.
    assert call.kwargs["events"] == [
        {"body": [{"n": n} for n in range(1, 9)]},
        {"body": [{"n": 9}]},
    ]


@pytest.mark.parametrize("suffix", ["/wait", "/draft"])
def test_wait_and_draft_need_wait_mode(route: Route, suffix: str) -> None:
    route.awaitable = False

    response = route.client.post(_url(suffix), json={"alert": "x"})

    assert response.status_code == 409
    assert "wait mode off" in response.json()["detail"]
    route.today.assert_not_awaited()
    route.started.assert_not_awaited()


async def test_webhook_targets_record_dispatch_starts_metric(
    outbox: AsyncSession,
    triggers: TriggersService,
    plan: Plan,
    starts: Starts,
    svc_role: Role,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Webhook in-request starts record started, dropped and queued on triggers.dispatch.starts."""
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    counter = provider.get_meter("tracecat.triggers").create_counter(
        "triggers.dispatch.starts"
    )
    monkeypatch.setattr(trigger_start, "_STARTS", counter)

    setup = await _webhook_with_targets(outbox, triggers, plan)
    broken = Workflow(
        workspace_id=triggers.workspace_id,
        title="Unpublished",
        description="",
        version=None,
    )
    outbox.add(broken)
    await outbox.commit()
    await triggers.create_binding(setup.trigger_id, _workflow_target(broken.id))

    assert svc_role.organization_id is not None
    response = await start_webhook_targets(
        workspace_id=triggers.workspace_id,
        organization_id=svc_role.organization_id,
        trigger_id=setup.trigger_id,
        events=[{"body": {"alert": 1}}],
    )
    assert [run["status"] for run in response["runs"]].count("started") == 3
    assert [run["status"] for run in response["runs"]].count("dropped") == 1

    # Also verify a retryable failure records queued under the same counter.
    starts.agent.side_effect = RuntimeError("agent runner unavailable")
    response_retry = await start_webhook_targets(
        workspace_id=triggers.workspace_id,
        organization_id=svc_role.organization_id,
        trigger_id=setup.trigger_id,
        events=[{"body": {"alert": 2}}],
    )
    assert [run["status"] for run in response_retry["runs"]].count("started") == 2
    assert [run["status"] for run in response_retry["runs"]].count("queued") == 1
    assert [run["status"] for run in response_retry["runs"]].count("dropped") == 1

    data = reader.get_metrics_data()
    assert data is not None
    counts: dict[tuple[str, str], int] = {}
    for resource_metrics in data.resource_metrics:
        for scope_metrics in resource_metrics.scope_metrics:
            for metric in scope_metrics.metrics:
                if metric.name != "triggers.dispatch.starts":
                    continue
                for point in metric.data.data_points:
                    assert isinstance(point, NumberDataPoint)
                    attrs = point.attributes or {}
                    key = (str(attrs["target_type"]), str(attrs["outcome"]))
                    counts[key] = int(point.value)

    assert counts == {
        ("workflow", "started"): 4,
        ("workflow", "dropped"): 2,
        ("agent", "started"): 1,
        ("agent", "queued"): 1,
    }
    provider.shutdown()


async def test_inline_webhook_drop_persists_outcomes_and_emits_terminal_drop_alert(
    outbox: AsyncSession,
    triggers: TriggersService,
    svc_workspace: Workspace,
    plan: Plan,
    starts: Starts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An inline webhook request that starts two workflows and permanently drops
    an oversized agent message persists per-binding outcomes, classifies the row
    as partial, and emits a terminal-drop owner alert."""
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    meter = provider.get_meter("tracecat.triggers")
    monkeypatch.setattr(
        dispatch,
        "_DELIVERY_OUTCOMES",
        meter.create_counter("triggers.dispatch.delivery_outcomes"),
    )
    monkeypatch.setattr(
        dispatch,
        "_TERMINAL_DROPS",
        meter.create_counter("triggers.dispatch.terminal_drops"),
    )
    error_log = MagicMock()
    monkeypatch.setattr(dispatch.logger, "error", error_log)

    try:
        setup = await _webhook_with_targets(outbox, triggers, plan)
        response = await start_webhook_targets(
            workspace_id=svc_workspace.id,
            organization_id=svc_workspace.organization_id,
            trigger_id=setup.trigger_id,
            events=[WebhookEvent(body={"text": "<" * 200_000})],
        )

        assert {_target(run): run["status"] for run in response["runs"]} == {
            _wf(setup.own): "started",
            _wf(setup.other): "started",
            "agent": "dropped",
        }
        assert await _outbox_rows(outbox) == []

        outcomes = list(
            (
                await outbox.scalars(
                    select(TriggerDispatchOutcome).where(
                        TriggerDispatchOutcome.workspace_id == svc_workspace.id,
                        TriggerDispatchOutcome.trigger_id == setup.trigger_id,
                    )
                )
            ).all()
        )
        by_binding = {row.binding_id: row for row in outcomes}
        assert set(by_binding) == {
            setup.own_binding,
            setup.other_binding,
            setup.agent_binding,
        }
        assert by_binding[setup.own_binding].status == "started"
        assert by_binding[setup.other_binding].status == "started"
        assert by_binding[setup.agent_binding].status == "dropped"
        assert by_binding[setup.agent_binding].last_error is not None

        alert_calls = [
            call
            for call in error_log.call_args_list
            if call.kwargs.get("alert_type") == "trigger_dispatch_terminal_drop"
        ]
        assert len(alert_calls) == 1
        assert alert_calls[0].kwargs["delivery_status"] == "partial"
        assert alert_calls[0].kwargs["reason"] == "permanent_drop"
        assert alert_calls[0].kwargs["dropped_binding_ids"] == [
            str(setup.agent_binding)
        ]
        assert alert_calls[0].kwargs["started_binding_ids"] == sorted(
            [str(setup.own_binding), str(setup.other_binding)]
        )

        data = reader.get_metrics_data()
        assert data is not None
        terminal_counts: dict[tuple[str, str], int] = {}
        delivery_counts: dict[str, int] = {}
        for resource_metrics in data.resource_metrics:
            for scope_metrics in resource_metrics.scope_metrics:
                for metric in scope_metrics.metrics:
                    for point in metric.data.data_points:
                        assert isinstance(point, NumberDataPoint)
                        attrs = point.attributes or {}
                        if metric.name == "triggers.dispatch.terminal_drops":
                            terminal_counts[
                                (str(attrs["reason"]), str(attrs["delivery_status"]))
                            ] = int(point.value)
                        elif metric.name == "triggers.dispatch.delivery_outcomes":
                            delivery_counts[str(attrs["status"])] = int(point.value)
        assert delivery_counts == {"partial": 1}
        assert terminal_counts == {("permanent_drop", "partial"): 1}
    finally:
        provider.shutdown()


async def test_retained_webhook_error_persists_inline_drop_and_classifies_partial(
    outbox: AsyncSession,
    triggers: TriggersService,
    svc_workspace: Workspace,
    plan: Plan,
    starts: Starts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When workflow A starts, agent B permanently drops, and workflow C fails
    transiently, the retained row persists all three outcomes and alerts on B
    immediately. Disabling B before retry still classifies the row partial."""
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    meter = provider.get_meter("tracecat.triggers")
    monkeypatch.setattr(
        dispatch,
        "_DELIVERY_OUTCOMES",
        meter.create_counter("triggers.dispatch.delivery_outcomes"),
    )
    monkeypatch.setattr(
        dispatch,
        "_TERMINAL_DROPS",
        meter.create_counter("triggers.dispatch.terminal_drops"),
    )
    error_log = MagicMock()
    monkeypatch.setattr(dispatch.logger, "error", error_log)

    try:
        setup = await _webhook_with_targets(outbox, triggers, plan)
        other_wf = WorkflowUUID.new(setup.other)

        async def _flaky_other(**kwargs: Any) -> None:
            if kwargs["wf_id"] == other_wf:
                raise ConnectionError("temporal unavailable")

        starts.workflow.side_effect = _flaky_other
        response = await start_webhook_targets(
            workspace_id=svc_workspace.id,
            organization_id=svc_workspace.organization_id,
            trigger_id=setup.trigger_id,
            events=[WebhookEvent(body={"text": "<" * 200_000})],
        )

        assert {_target(run): run["status"] for run in response["runs"]} == {
            _wf(setup.own): "started",
            _wf(setup.other): "queued",
            "agent": "dropped",
        }
        [row] = await _outbox_rows(outbox)
        row_id = row.id

        inline_outcomes = {
            o.binding_id: o.status
            for o in (
                await outbox.scalars(
                    select(TriggerDispatchOutcome).where(
                        TriggerDispatchOutcome.outbox_id == row_id
                    )
                )
            ).all()
        }
        assert inline_outcomes == {
            setup.own_binding: "started",
            setup.other_binding: "retryable_failed",
            setup.agent_binding: "dropped",
        }
        alert_calls = [
            call
            for call in error_log.call_args_list
            if call.kwargs.get("alert_type") == "trigger_dispatch_terminal_drop"
        ]
        assert len(alert_calls) == 1
        assert alert_calls[0].kwargs["reason"] == "permanent_drop"
        assert alert_calls[0].kwargs["dropped_binding_ids"] == [
            str(setup.agent_binding)
        ]

        # Disable the dropped agent binding before the dispatcher retries.
        await outbox.execute(
            delete(TriggerBinding).where(TriggerBinding.id == setup.agent_binding)
        )
        await outbox.execute(
            update(EventOutbox)
            .where(EventOutbox.id == row_id)
            .values(next_attempt_at=func.now() - timedelta(seconds=1))
        )
        await outbox.commit()

        starts.workflow.side_effect = None
        result = await TriggerOutboxDispatcher().dispatch_batch()
        assert (result.claimed, result.delivered, result.partial) == (1, 1, 1)
        assert await _outbox_rows(outbox) == []
        # Only the failed workflow was retried; already-started own was skipped.
        assert len(starts.workflow.await_args_list) == 3

        final_outcomes = {
            o.binding_id: o.status
            for o in (
                await outbox.scalars(
                    select(TriggerDispatchOutcome).where(
                        TriggerDispatchOutcome.outbox_id == row_id
                    )
                )
            ).all()
        }
        assert final_outcomes == {
            setup.own_binding: "started",
            setup.other_binding: "started",
            setup.agent_binding: "dropped",
        }
        # No duplicate alert for the already-alerted agent drop.
        final_alerts = [
            call
            for call in error_log.call_args_list
            if call.kwargs.get("alert_type") == "trigger_dispatch_terminal_drop"
        ]
        assert len(final_alerts) == 1

        data = reader.get_metrics_data()
        assert data is not None
        delivery_counts: dict[str, int] = {}
        for resource_metrics in data.resource_metrics:
            for scope_metrics in resource_metrics.scope_metrics:
                for metric in scope_metrics.metrics:
                    if metric.name != "triggers.dispatch.delivery_outcomes":
                        continue
                    for point in metric.data.data_points:
                        assert isinstance(point, NumberDataPoint)
                        attrs = point.attributes or {}
                        delivery_counts[str(attrs["status"])] = int(point.value)
        assert delivery_counts == {"partial": 1}
    finally:
        provider.shutdown()


async def test_handed_off_webhook_persists_inline_drop_and_classifies_partial(
    outbox: AsyncSession,
    triggers: TriggersService,
    svc_workspace: Workspace,
    plan: Plan,
    starts: Starts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When an inline webhook hands off to an installed extension target after
    starting a workflow and permanently dropping an oversized agent message,
    persisted outcomes survive disabling the agent binding before dispatch."""

    class _InlineExtDispatcher:
        def __init__(self) -> None:
            self.dispatched: list[uuid.UUID] = []

        @property
        def target_type(self) -> str:
            return "ext_sink"

        @property
        def execute_scope(self) -> str | None:
            return "workflow:execute"

        async def prepare_batch(
            self, session: AsyncSession, targets: Sequence[ExtensionTarget]
        ) -> object:
            del session, targets
            return None

        async def dispatch(
            self,
            *,
            row: ClaimedRow,
            target: ExtensionTarget,
            role: Role,
            trigger_chain: Sequence[uuid.UUID],
            prepared: object,
        ) -> StartOutcome:
            del row, role, trigger_chain, prepared
            self.dispatched.append(target.binding_id)
            return "started"

    class _InlineTriggerExtension:
        def handlers(self) -> Sequence[Any]:
            return ()

        def target_dispatchers(self) -> Sequence[Any]:
            return (ext_dispatcher,)

    ext_dispatcher = _InlineExtDispatcher()
    entry = SimpleNamespace(
        name="inline_ext",
        load=MagicMock(return_value=_InlineTriggerExtension),
    )
    monkeypatch.setattr(extensions, "entry_points", MagicMock(return_value=[entry]))
    extensions.load_trigger_extensions.cache_clear()

    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    meter = provider.get_meter("tracecat.triggers")
    monkeypatch.setattr(
        dispatch,
        "_DELIVERY_OUTCOMES",
        meter.create_counter("triggers.dispatch.delivery_outcomes"),
    )
    monkeypatch.setattr(
        dispatch,
        "_TERMINAL_DROPS",
        meter.create_counter("triggers.dispatch.terminal_drops"),
    )
    error_log = MagicMock()
    monkeypatch.setattr(dispatch.logger, "error", error_log)

    try:
        setup = await _webhook_with_targets(outbox, triggers, plan)
        ext_target_trigger = Trigger(
            workspace_id=svc_workspace.id,
            kind="webhook",
            name="Ext sink target",
            status="online",
        )
        outbox.add(ext_target_trigger)
        await outbox.flush()
        ext_binding = TriggerBinding(
            workspace_id=svc_workspace.id,
            trigger_id=setup.trigger_id,
            target_type="ext_sink",
            target_trigger_id=ext_target_trigger.id,
        )
        outbox.add(ext_binding)
        await outbox.commit()

        response = await start_webhook_targets(
            workspace_id=svc_workspace.id,
            organization_id=svc_workspace.organization_id,
            trigger_id=setup.trigger_id,
            events=[WebhookEvent(body={"text": "<" * 200_000})],
        )
        assert {_target(run): run["status"] for run in response["runs"]} == {
            _wf(setup.own): "started",
            _wf(setup.other): "started",
            "agent": "dropped",
        }
        [row] = await _outbox_rows(outbox)
        row_id = row.id
        assert row.attempts == 0

        inline_outcomes = {
            o.binding_id: o.status
            for o in (
                await outbox.scalars(
                    select(TriggerDispatchOutcome).where(
                        TriggerDispatchOutcome.outbox_id == row_id
                    )
                )
            ).all()
        }
        assert inline_outcomes == {
            setup.own_binding: "started",
            setup.other_binding: "started",
            setup.agent_binding: "dropped",
        }
        alert_calls = [
            call
            for call in error_log.call_args_list
            if call.kwargs.get("alert_type") == "trigger_dispatch_terminal_drop"
        ]
        assert len(alert_calls) == 1
        assert alert_calls[0].kwargs["reason"] == "permanent_drop"
        assert alert_calls[0].kwargs["dropped_binding_ids"] == [
            str(setup.agent_binding)
        ]

        # Disable the dropped agent binding before the dispatcher picks up the hand-off.
        await outbox.execute(
            delete(TriggerBinding).where(TriggerBinding.id == setup.agent_binding)
        )
        await outbox.commit()

        result = await TriggerOutboxDispatcher().dispatch_batch()
        assert (result.claimed, result.delivered, result.partial) == (1, 1, 1)
        assert await _outbox_rows(outbox) == []
        # Built-in workflows were already started inline and skipped on hand-off.
        assert len(starts.workflow.await_args_list) == 2
        assert ext_dispatcher.dispatched == [ext_binding.id]

        final_outcomes = {
            o.binding_id: o.status
            for o in (
                await outbox.scalars(
                    select(TriggerDispatchOutcome).where(
                        TriggerDispatchOutcome.outbox_id == row_id
                    )
                )
            ).all()
        }
        assert final_outcomes == {
            setup.own_binding: "started",
            setup.other_binding: "started",
            setup.agent_binding: "dropped",
            ext_binding.id: "started",
        }

        data = reader.get_metrics_data()
        assert data is not None
        delivery_counts: dict[str, int] = {}
        for resource_metrics in data.resource_metrics:
            for scope_metrics in resource_metrics.scope_metrics:
                for metric in scope_metrics.metrics:
                    if metric.name != "triggers.dispatch.delivery_outcomes":
                        continue
                    for point in metric.data.data_points:
                        assert isinstance(point, NumberDataPoint)
                        attrs = point.attributes or {}
                        delivery_counts[str(attrs["status"])] = int(point.value)
        assert delivery_counts == {"partial": 1}
    finally:
        extensions.load_trigger_extensions.cache_clear()
        provider.shutdown()


async def test_clean_inline_webhook_delivery_writes_zero_outcome_rows(
    outbox: AsyncSession,
    triggers: TriggersService,
    svc_workspace: Workspace,
    plan: Plan,
    starts: Starts,
) -> None:
    """A clean inline webhook delivery where all targets start deletes the
    outbox row and writes zero rows to trigger_dispatch_outcome."""
    setup = await _webhook_with_targets(outbox, triggers, plan)
    response = await start_webhook_targets(
        workspace_id=svc_workspace.id,
        organization_id=svc_workspace.organization_id,
        trigger_id=setup.trigger_id,
        events=[WebhookEvent(body={"alert": "ok"})],
    )

    assert {_target(run): run["status"] for run in response["runs"]} == {
        _wf(setup.own): "started",
        _wf(setup.other): "started",
        "agent": "started",
    }
    assert await _outbox_rows(outbox) == []
    outcomes = list(
        (
            await outbox.scalars(
                select(TriggerDispatchOutcome).where(
                    TriggerDispatchOutcome.workspace_id == svc_workspace.id
                )
            )
        ).all()
    )
    assert outcomes == []
