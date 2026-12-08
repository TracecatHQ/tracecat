"""Schedules that start several targets, behind ``trigger_targets``.

A schedule whose only target is its own workflow keeps today's Temporal
action. Any other set of targets switches the action to the starter workflow,
whose activity (``start_schedule_targets``) starts every online target once
per fire. These tests cover the service side (the switch, decisions 2a, 4a
and 5a) and the activity with its starts recorded; the Temporal side is in
``tests/temporal/test_schedule_targets_temporal.py``.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.service import RPCError, RPCStatusCode

from tracecat.auth.types import Role
from tracecat.db import locks as db_locks
from tracecat.db.locks import derive_lock_key_from_parts
from tracecat.db.models import (
    AgentPreset,
    Schedule,
    Trigger,
    TriggerBinding,
    Workflow,
    WorkflowDefinition,
    Workspace,
)
from tracecat.dsl.common import DSLInput
from tracecat.identifiers.schedules import ScheduleUUID
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.dispatch_types import AgentTarget, WorkflowTarget
from tracecat.triggers.enums import (
    TriggerErrorCode,
    TriggerKind,
    TriggerStatus,
    TriggerTargetType,
)
from tracecat.triggers.exceptions import TriggerError
from tracecat.triggers.handlers import schedule as schedule_handler
from tracecat.triggers.schemas import (
    AgentBindingTarget,
    ScheduleTriggerConfig,
    TriggerBindingCreate,
    TriggerBindingUpdate,
    TriggerCreate,
    WorkflowBindingTarget,
)
from tracecat.triggers.service import TriggersService
from tracecat.triggers.start import trigger_exec_id, trigger_run_uuid
from tracecat.workflow.executions.enums import TriggerType
from tracecat.workflow.schedules import bridge, starter
from tracecat.workflow.schedules.schemas import (
    ScheduleCreate,
    StartScheduleTargetsInput,
)
from tracecat.workflow.schedules.service import WorkflowSchedulesService
from tracecat.workflow.store.import_service import WorkflowImportService
from tracecat.workflow.store.schemas import RemoteWorkflowSchedule

pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.anyio]

_LOCKED = "runs its schedule's workflow only"


@dataclass
class _Temporal:
    """Records every schedules bridge call; nothing reaches Temporal."""

    created: list[uuid.UUID] = field(default_factory=list)
    deleted: list[uuid.UUID] = field(default_factory=list)
    to_starter: list[uuid.UUID] = field(default_factory=list)
    to_workflow: list[tuple[uuid.UUID, uuid.UUID, float | None]] = field(
        default_factory=list
    )
    fail_switch: bool = False


@pytest.fixture
def temporal(monkeypatch: pytest.MonkeyPatch) -> _Temporal:
    fake = _Temporal()

    async def _create(*, schedule_id: uuid.UUID, **_: Any) -> Any:
        fake.created.append(uuid.UUID(str(schedule_id)))
        return SimpleNamespace(id=str(schedule_id))

    async def _update(*_: Any, **__: Any) -> None:
        return None

    async def _delete(schedule_id: Any) -> None:
        fake.deleted.append(uuid.UUID(str(schedule_id)))

    async def _to_starter(schedule_id: Any) -> None:
        if fake.fail_switch:
            raise RuntimeError("Temporal is unavailable")
        fake.to_starter.append(uuid.UUID(str(schedule_id)))

    async def _to_workflow(
        schedule_id: Any, workflow_id: Any, *, timeout: float | None
    ) -> None:
        fake.to_workflow.append(
            (uuid.UUID(str(schedule_id)), uuid.UUID(str(workflow_id)), timeout)
        )

    monkeypatch.setattr(bridge, "create_schedule", _create)
    monkeypatch.setattr(bridge, "update_schedule", _update)
    monkeypatch.setattr(bridge, "delete_schedule", _delete)
    monkeypatch.setattr(bridge, "use_starter_action", _to_starter)
    monkeypatch.setattr(bridge, "use_workflow_action", _to_workflow)
    monkeypatch.setattr(schedule_handler, "get_temporal_client", AsyncMock())
    monkeypatch.setattr(
        schedule_handler, "trigger_id_registered", AsyncMock(return_value=True)
    )
    return fake


@dataclass
class _Plan:
    trigger_targets: bool = True


@pytest.fixture
def plan(monkeypatch: pytest.MonkeyPatch) -> _Plan:
    state = _Plan()

    async def _has(_: Any, entitlement: Entitlement) -> bool:
        if entitlement == Entitlement.TRIGGER_TARGETS:
            return state.trigger_targets
        return True

    monkeypatch.setattr(TriggersService, "has_entitlement", _has)
    return state


@pytest.fixture
def switch_backs(monkeypatch: pytest.MonkeyPatch) -> list[uuid.UUID]:
    """Record the after-commit switch back instead of running it."""
    calls: list[uuid.UUID] = []

    def _record(_: uuid.UUID, trigger_id: uuid.UUID) -> Any:
        async def _noop() -> None:
            return None

        calls.append(trigger_id)
        return _noop

    monkeypatch.setattr(schedule_handler, "_switch_back_after_commit", _record)
    return calls


@pytest.fixture
def triggers(session: AsyncSession, svc_role: Role) -> TriggersService:
    return TriggersService(session, svc_role)


def _definition(title: str) -> dict[str, Any]:
    dsl = DSLInput.model_validate(
        {
            "title": title,
            "description": "",
            "entrypoint": {"ref": "start"},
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


async def _workflow(
    session: AsyncSession, workspace_id: uuid.UUID, title: str, *, published: bool
) -> uuid.UUID:
    workflow = Workflow(
        workspace_id=workspace_id,
        title=title,
        description="",
        version=1 if published else None,
    )
    session.add(workflow)
    await session.flush()
    if published:
        session.add(
            WorkflowDefinition(
                workspace_id=workspace_id,
                workflow_id=workflow.id,
                version=1,
                content=_definition(title),
            )
        )
    await session.commit()
    return workflow.id


async def _preset(session: AsyncSession, workspace_id: uuid.UUID) -> uuid.UUID:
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


@dataclass(frozen=True)
class _Setup:
    trigger_id: uuid.UUID
    schedule_id: uuid.UUID
    own: uuid.UUID
    own_binding: uuid.UUID
    other: uuid.UUID
    preset: uuid.UUID


async def _schedule_trigger(
    session: AsyncSession,
    triggers: TriggersService,
    workspace: Workspace,
    **settings: Any,
) -> _Setup:
    own = await _workflow(session, workspace.id, "Nightly", published=True)
    other = await _workflow(session, workspace.id, "Report", published=True)
    preset = await _preset(session, workspace.id)
    spec: dict[str, Any] = {"every": timedelta(minutes=1)} | settings
    created = await triggers.create_trigger(
        TriggerCreate(
            name="Nightly schedule",
            status=TriggerStatus.ONLINE,
            config=ScheduleTriggerConfig.model_validate(
                {"kind": TriggerKind.SCHEDULE, "workflow_id": own} | spec
            ),
        )
    )
    trigger_id = created.id
    read = await triggers.get_trigger(trigger_id)
    [binding] = read.bindings
    schedule_id = await session.scalar(
        select(Schedule.id).where(Schedule.trigger_id == trigger_id)
    )
    assert schedule_id is not None
    return _Setup(
        trigger_id=trigger_id,
        schedule_id=schedule_id,
        own=own,
        own_binding=binding.id,
        other=other,
        preset=preset,
    )


def _bind_workflow(workflow_id: uuid.UUID) -> TriggerBindingCreate:
    return TriggerBindingCreate(
        target=WorkflowBindingTarget(
            type=TriggerTargetType.WORKFLOW, workflow_id=WorkflowUUID.new(workflow_id)
        )
    )


def _bind_agent(preset_id: uuid.UUID) -> TriggerBindingCreate:
    return TriggerBindingCreate(
        target=AgentBindingTarget(
            type=TriggerTargetType.AGENT,
            agent_preset_id=preset_id,
            instruction="Summarize the night",
        )
    )


async def _binding_rows(
    session: AsyncSession, trigger_id: uuid.UUID
) -> list[tuple[str, uuid.UUID | None, uuid.UUID | None, str]]:
    rows = await session.execute(
        select(
            TriggerBinding.target_type,
            TriggerBinding.workflow_id,
            TriggerBinding.agent_preset_id,
            TriggerBinding.status,
        )
        .where(TriggerBinding.trigger_id == trigger_id)
        .order_by(TriggerBinding.created_at, TriggerBinding.surrogate_id)
        .execution_options(populate_existing=True)
    )
    return list(rows.tuples().all())


# ----- Targets and the Temporal action -----


async def test_an_own_workflow_only_schedule_never_touches_the_action(
    session: AsyncSession,
    svc_workspace: Workspace,
    triggers: TriggersService,
    plan: _Plan,
    temporal: _Temporal,
    switch_backs: list[uuid.UUID],
) -> None:
    """Creating a schedule is today's code: one workflow action, no switch."""
    setup = await _schedule_trigger(session, triggers, svc_workspace)

    assert temporal.created == [setup.schedule_id]
    assert temporal.to_starter == []
    assert switch_backs == []
    assert await _binding_rows(session, setup.trigger_id) == [
        ("workflow", setup.own, None, "online")
    ]


async def test_other_targets_switch_to_the_starter_and_back(
    session: AsyncSession,
    svc_workspace: Workspace,
    triggers: TriggersService,
    plan: _Plan,
    temporal: _Temporal,
    switch_backs: list[uuid.UUID],
) -> None:
    setup = await _schedule_trigger(session, triggers, svc_workspace)

    other = await triggers.create_binding(setup.trigger_id, _bind_workflow(setup.other))
    other_id = other.id
    agent = await triggers.create_binding(setup.trigger_id, _bind_agent(setup.preset))
    agent_id = agent.id
    assert temporal.to_starter == [setup.schedule_id, setup.schedule_id]
    assert await _binding_rows(session, setup.trigger_id) == [
        ("workflow", setup.own, None, "online"),
        ("workflow", setup.other, None, "online"),
        ("agent", None, setup.preset, "online"),
    ]

    # An offline target is still a target: the starter stays.
    await triggers.update_binding(
        setup.trigger_id, agent_id, TriggerBindingUpdate(status=TriggerStatus.OFFLINE)
    )
    await triggers.delete_binding(setup.trigger_id, other_id)
    assert switch_backs == []

    # Back to its own workflow alone: switched back, after the commit.
    await triggers.delete_binding(setup.trigger_id, agent_id)
    assert switch_backs == [setup.trigger_id]
    assert len(temporal.to_starter) == 4


async def test_a_failed_switch_refuses_the_change(
    session: AsyncSession,
    svc_workspace: Workspace,
    triggers: TriggersService,
    plan: _Plan,
    temporal: _Temporal,
    switch_backs: list[uuid.UUID],
) -> None:
    setup = await _schedule_trigger(session, triggers, svc_workspace)
    temporal.fail_switch = True

    with pytest.raises(TriggerError) as e:
        await triggers.create_binding(setup.trigger_id, _bind_workflow(setup.other))

    assert e.value.code is TriggerErrorCode.CONFLICT
    assert await _binding_rows(session, setup.trigger_id) == [
        ("workflow", setup.own, None, "online")
    ]


async def test_a_target_added_right_after_create_waits_for_the_schedule(
    session: AsyncSession,
    svc_workspace: Workspace,
    triggers: TriggersService,
    plan: _Plan,
    temporal: _Temporal,
    switch_backs: list[uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Temporal schedule is created after commit; the switch waits for it."""
    setup = await _schedule_trigger(session, triggers, svc_workspace)
    misses = [RPCError("not found", RPCStatusCode.NOT_FOUND, b"")] * 2

    async def _late(schedule_id: Any) -> None:
        if misses:
            raise misses.pop()
        temporal.to_starter.append(uuid.UUID(str(schedule_id)))

    monkeypatch.setattr(bridge, "use_starter_action", _late)
    monkeypatch.setattr(schedule_handler, "_SWITCH_NOT_FOUND_DELAY_SECONDS", 0)

    await triggers.create_binding(setup.trigger_id, _bind_workflow(setup.other))

    assert temporal.to_starter == [setup.schedule_id]
    assert len(await _binding_rows(session, setup.trigger_id)) == 2


async def test_a_failed_commit_switches_the_action_back(
    session: AsyncSession,
    svc_workspace: Workspace,
    triggers: TriggersService,
    plan: _Plan,
    temporal: _Temporal,
    switch_backs: list[uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The switch to the starter happens before the commit; a rollback undoes it."""
    setup = await _schedule_trigger(session, triggers, svc_workspace)
    real_commit = session.commit

    async def _fail_once() -> None:
        monkeypatch.setattr(session, "commit", real_commit)
        raise RuntimeError("the database went away")

    monkeypatch.setattr(session, "commit", _fail_once)
    with pytest.raises(RuntimeError, match="went away"):
        await triggers.create_binding(setup.trigger_id, _bind_workflow(setup.other))

    assert temporal.to_starter == [setup.schedule_id]
    # The switch back re-reads the bindings under the lock: only the own
    # workflow is left, so the action goes back to it.
    assert switch_backs == [setup.trigger_id]
    assert await _binding_rows(session, setup.trigger_id) == [
        ("workflow", setup.own, None, "online")
    ]

    # A committed change leaves the starter in place.
    await triggers.create_binding(setup.trigger_id, _bind_workflow(setup.other))
    assert switch_backs == [setup.trigger_id]


async def test_the_own_workflow_cannot_be_removed_from_the_targets(
    session: AsyncSession,
    svc_workspace: Workspace,
    triggers: TriggersService,
    plan: _Plan,
    temporal: _Temporal,
    switch_backs: list[uuid.UUID],
) -> None:
    """Decision 5a, with the plan feature on and another target present."""
    setup = await _schedule_trigger(session, triggers, svc_workspace)
    await triggers.create_binding(setup.trigger_id, _bind_workflow(setup.other))

    for call in (
        lambda: triggers.update_binding(
            setup.trigger_id,
            setup.own_binding,
            TriggerBindingUpdate(status=TriggerStatus.OFFLINE),
        ),
        lambda: triggers.delete_binding(setup.trigger_id, setup.own_binding),
    ):
        with pytest.raises(TriggerError, match="always starts its own workflow"):
            await call()

    assert ("workflow", setup.own, None, "online") in await _binding_rows(
        session, setup.trigger_id
    )


async def test_without_the_feature_only_leftover_targets_can_stop(
    session: AsyncSession,
    svc_workspace: Workspace,
    triggers: TriggersService,
    plan: _Plan,
    temporal: _Temporal,
    switch_backs: list[uuid.UUID],
) -> None:
    """Decision 2a: nothing is deleted; leftovers may be turned off or removed.

    Everything else gets the refusal an organization without the feature
    has always had.
    """
    setup = await _schedule_trigger(session, triggers, svc_workspace)
    other = await triggers.create_binding(setup.trigger_id, _bind_workflow(setup.other))
    other_id = other.id
    agent = await triggers.create_binding(setup.trigger_id, _bind_agent(setup.preset))
    agent_id = agent.id
    plan.trigger_targets = False

    for call in (
        lambda: triggers.create_binding(setup.trigger_id, _bind_agent(setup.preset)),
        lambda: triggers.update_binding(
            setup.trigger_id,
            setup.own_binding,
            TriggerBindingUpdate(status=TriggerStatus.OFFLINE),
        ),
        lambda: triggers.delete_binding(setup.trigger_id, setup.own_binding),
        lambda: triggers.update_binding(
            setup.trigger_id,
            agent_id,
            TriggerBindingUpdate(instruction="Do something else"),
        ),
    ):
        with pytest.raises(TriggerError, match=_LOCKED):
            await call()

    await triggers.update_binding(
        setup.trigger_id, other_id, TriggerBindingUpdate(status=TriggerStatus.OFFLINE)
    )
    with pytest.raises(TriggerError, match=_LOCKED):
        await triggers.update_binding(
            setup.trigger_id,
            other_id,
            TriggerBindingUpdate(status=TriggerStatus.ONLINE),
        )
    await triggers.delete_binding(setup.trigger_id, agent_id)

    assert await _binding_rows(session, setup.trigger_id) == [
        ("workflow", setup.own, None, "online"),
        ("workflow", setup.other, None, "offline"),
    ]


# ----- Switching back after commit -----


@pytest.fixture
def handler_session(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> AsyncSession:
    """Route the switch back's own session to the test's."""

    @contextlib.asynccontextmanager
    async def _session() -> AsyncGenerator[AsyncSession]:
        yield session

    monkeypatch.setattr(
        schedule_handler, "get_async_session_bypass_rls_context_manager", _session
    )
    return session


async def test_switching_back_reads_the_targets_again(
    session: AsyncSession,
    svc_workspace: Workspace,
    triggers: TriggersService,
    plan: _Plan,
    temporal: _Temporal,
    handler_session: AsyncSession,
) -> None:
    """A target added after the change that queued the switch back keeps it."""
    setup = await _schedule_trigger(session, triggers, svc_workspace, timeout=30)
    switch_back = schedule_handler._switch_back_after_commit(
        svc_workspace.id, setup.trigger_id
    )

    session.add(
        TriggerBinding(
            workspace_id=svc_workspace.id,
            trigger_id=setup.trigger_id,
            target_type=TriggerTargetType.AGENT.value,
            agent_preset_id=setup.preset,
            instruction="Look",
            status="online",
        )
    )
    await session.commit()
    await switch_back()
    assert temporal.to_workflow == []

    await session.execute(
        delete(TriggerBinding).where(
            TriggerBinding.trigger_id == setup.trigger_id,
            TriggerBinding.target_type == TriggerTargetType.AGENT.value,
        )
    )
    await session.commit()
    await switch_back()
    assert temporal.to_workflow == [(setup.schedule_id, setup.own, 30.0)]


# ----- Decision 4a: unchanged schedules survive a replace -----


async def test_a_workflow_edit_keeps_an_unchanged_schedule_with_targets(
    session: AsyncSession,
    svc_workspace: Workspace,
    svc_role: Role,
    triggers: TriggersService,
    plan: _Plan,
    temporal: _Temporal,
    switch_backs: list[uuid.UUID],
) -> None:
    kept = await _schedule_trigger(session, triggers, svc_workspace)
    await triggers.create_binding(kept.trigger_id, _bind_agent(kept.preset))
    schedules = WorkflowSchedulesService(session, role=svc_role)
    own_only = await schedules.create_schedule(
        ScheduleCreate(workflow_id=WorkflowUUID.new(kept.own), cron="0 9 * * *")
    )
    own_only_id = own_only.id
    changed = await schedules.create_schedule(
        ScheduleCreate(workflow_id=WorkflowUUID.new(kept.own), cron="0 18 * * *")
    )
    changed_id, changed_trigger = changed.id, changed.trigger_id
    assert changed_trigger is not None
    await triggers.create_binding(changed_trigger, _bind_agent(kept.preset))
    temporal.created.clear()

    await schedules.replace_schedules(
        WorkflowUUID.new(kept.own),
        [
            ScheduleCreate(
                workflow_id=WorkflowUUID.new(kept.own), every=timedelta(minutes=1)
            ),
            ScheduleCreate(workflow_id=WorkflowUUID.new(kept.own), cron="0 9 * * *"),
            ScheduleCreate(workflow_id=WorkflowUUID.new(kept.own), cron="0 19 * * *"),
        ],
    )

    rows = (
        await session.execute(
            select(Schedule.id, Schedule.cron, Schedule.trigger_id)
            .where(Schedule.workflow_id == kept.own)
            .execution_options(populate_existing=True)
        )
    ).all()
    by_spec = {cron: (id_, trigger_id) for id_, cron, trigger_id in rows}
    # Unchanged with another target: same schedule, same trigger, same targets.
    assert by_spec[None] == (kept.schedule_id, kept.trigger_id)
    assert [t for t, *_ in await _binding_rows(session, kept.trigger_id)] == [
        "workflow",
        "agent",
    ]
    # Unchanged but only its own workflow: replaced, as always.
    assert by_spec["0 9 * * *"][0] != own_only_id
    # Changed: replaced with only its own workflow.
    assert changed_id not in {id_ for id_, _ in by_spec.values()}
    new_trigger = by_spec["0 19 * * *"][1]
    assert new_trigger is not None
    assert [t for t, *_ in await _binding_rows(session, new_trigger)] == ["workflow"]
    assert sorted(temporal.deleted) == sorted([own_only_id, changed_id])
    assert len(temporal.created) == 2


async def test_a_git_sync_keeps_an_unchanged_schedule_with_targets(
    session: AsyncSession,
    svc_workspace: Workspace,
    svc_role: Role,
    triggers: TriggersService,
    plan: _Plan,
    temporal: _Temporal,
    switch_backs: list[uuid.UUID],
) -> None:
    # The file carries no inputs; the kept schedule keeps its saved ones.
    kept = await _schedule_trigger(
        session, triggers, svc_workspace, inputs={"region": "eu"}
    )
    await triggers.create_binding(kept.trigger_id, _bind_agent(kept.preset))
    temporal.created.clear()
    workflow = await session.scalar(select(Workflow).where(Workflow.id == kept.own))
    assert workflow is not None
    importer = WorkflowImportService(session, role=svc_role)

    await importer._update_schedules(
        workflow,
        [
            RemoteWorkflowSchedule(every=timedelta(minutes=1)),
            RemoteWorkflowSchedule(cron="0 9 * * *"),
        ],
    )
    await session.commit()

    rows = (
        await session.execute(
            select(Schedule.id, Schedule.cron)
            .where(Schedule.workflow_id == kept.own)
            .execution_options(populate_existing=True)
        )
    ).all()
    assert {cron for _, cron in rows} == {None, "0 9 * * *"}
    assert (kept.schedule_id, None) in rows
    assert await session.scalar(
        select(Schedule.inputs).where(Schedule.id == kept.schedule_id)
    ) == {"region": "eu"}
    assert [t for t, *_ in await _binding_rows(session, kept.trigger_id)] == [
        "workflow",
        "agent",
    ]
    assert temporal.deleted == []
    assert len(temporal.created) == 1


# ----- The starter's activity -----


@dataclass
class _Starts:
    workflows: list[dict[str, Any]] = field(default_factory=list)
    agents: list[dict[str, Any]] = field(default_factory=list)
    runs: set[str] = field(default_factory=set)
    """Workflow run IDs Temporal holds; a start with a held ID is rejected."""
    turns: set[tuple[uuid.UUID, str]] = field(default_factory=set)
    """Agent turns by (session ID, request ID); a repeat returns the first."""
    fail_binding: uuid.UUID | None = None
    entitled: bool = True


@pytest.fixture
def starts(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> _Starts:
    """Run the activity on the test's session and record its starts."""
    recorded = _Starts()

    @contextlib.asynccontextmanager
    async def _session() -> AsyncGenerator[AsyncSession]:
        yield session

    async def _connect(*, role: Role, session: AsyncSession) -> Any:
        del session
        return SimpleNamespace(role=role)

    async def _start_workflow(executions: Any, **kwargs: Any) -> str:
        target: WorkflowTarget = kwargs["target"]
        if target.binding_id == recorded.fail_binding:
            raise RuntimeError("Temporal is unavailable")
        recorded.workflows.append(kwargs | {"role": executions.role})
        # Temporal's REJECT_DUPLICATE: a held run ID starts nothing.
        if kwargs["wf_exec_id"] in recorded.runs:
            return "already_started"
        recorded.runs.add(kwargs["wf_exec_id"])
        return "started"

    async def _start_agent(_: Any, **kwargs: Any) -> str:
        recorded.agents.append(kwargs)
        # The session and request IDs a real start derives; a repeat of the
        # same pair returns the first turn instead of starting another.
        target: AgentTarget = kwargs["target"]
        key = kwargs["occurrence_key"]
        recorded.turns.add((trigger_run_uuid(target.binding_id, key), key))
        return "started"

    @contextlib.asynccontextmanager
    async def _sessions(*, role: Role) -> AsyncGenerator[Any]:
        del role
        yield object()

    async def _entitled(
        _: Any,
        __: Any,
        entitlement: Entitlement,
        *,
        use_cache: bool = True,
    ) -> bool:
        assert entitlement == Entitlement.TRIGGER_TARGETS
        assert use_cache is False
        return recorded.entitled

    monkeypatch.setattr(
        starter, "get_async_session_bypass_rls_context_manager", _session
    )
    monkeypatch.setattr(starter.WorkflowExecutionsService, "connect", _connect)
    monkeypatch.setattr(starter, "start_workflow_target", _start_workflow)
    monkeypatch.setattr(starter, "start_agent_target", _start_agent)
    monkeypatch.setattr(starter.AgentSessionService, "with_session", _sessions)
    monkeypatch.setattr(starter, "is_org_entitled", _entitled)
    monkeypatch.setattr(starter, "get_temporal_client", AsyncMock())
    monkeypatch.setattr(starter, "trigger_id_registered", AsyncMock(return_value=True))
    return recorded


@dataclass(frozen=True)
class _Fired:
    setup: _Setup
    other_binding: uuid.UUID
    agent_binding: uuid.UUID
    unpublished_binding: uuid.UUID
    input: StartScheduleTargetsInput


async def _schedule_with_targets(
    session: AsyncSession,
    svc_workspace: Workspace,
    svc_role: Role,
    triggers: TriggersService,
    *,
    timeout: float = 120,
) -> _Fired:
    setup = await _schedule_trigger(
        session, triggers, svc_workspace, timeout=timeout, inputs={"region": "eu"}
    )
    other = await triggers.create_binding(setup.trigger_id, _bind_workflow(setup.other))
    agent = await triggers.create_binding(setup.trigger_id, _bind_agent(setup.preset))
    draft = await _workflow(session, svc_workspace.id, "Draft", published=False)
    unpublished = await triggers.create_binding(setup.trigger_id, _bind_workflow(draft))
    return _Fired(
        setup=setup,
        other_binding=other.id,
        agent_binding=agent.id,
        unpublished_binding=unpublished.id,
        input=StartScheduleTargetsInput(
            role=svc_role,
            schedule_id=ScheduleUUID.new(setup.schedule_id),
            scheduled_at=datetime(2026, 12, 1, 9, 0, tzinfo=UTC),
        ),
    )


async def test_a_fire_starts_every_online_target_once(
    session: AsyncSession,
    svc_workspace: Workspace,
    svc_role: Role,
    triggers: TriggersService,
    plan: _Plan,
    temporal: _Temporal,
    switch_backs: list[uuid.UUID],
    starts: _Starts,
) -> None:
    fired = await _schedule_with_targets(session, svc_workspace, svc_role, triggers)
    setup = fired.setup
    key = "2026-12-01T09:00:00+00:00"

    started = await starter.start_schedule_targets(fired.input)

    # The unpublished workflow is dropped; the other three start.
    assert started == 3
    by_workflow = {w["target"].workflow_id: w for w in starts.workflows}
    assert set(by_workflow) == {setup.own, setup.other}
    own = by_workflow[setup.own]
    assert own["wf_exec_id"] == trigger_exec_id(setup.own_binding, key, setup.own)
    assert by_workflow[setup.other]["wf_exec_id"] == trigger_exec_id(
        fired.other_binding, key, setup.other
    )
    for start in by_workflow.values():
        # What a scheduled run sees today: inputs and time anchor.
        assert start["payload"] == {"region": "eu"}
        assert start["trigger_type"] is TriggerType.SCHEDULED
        assert start["time_anchor"] == fired.input.scheduled_at
        assert start["trigger_chain"] == [setup.trigger_id]
        assert start["target"].trigger_id == setup.trigger_id
    # The own workflow keeps the schedule's runner role and timeout; another
    # workflow starts as the trigger service, with its own timeout setting.
    assert own["role"] == svc_role
    assert own["execution_timeout"] == timedelta(seconds=120)
    other = by_workflow[setup.other]
    assert other["role"].service_id == "tracecat-triggers"
    assert other["execution_timeout"] is None
    [agent] = starts.agents
    target: AgentTarget = agent["target"]
    assert target.binding_id == fired.agent_binding
    assert agent["occurrence_key"] == key
    assert "Summarize the night" in agent["message"]
    assert key in agent["message"]
    assert '"region":"eu"' in agent["message"]


async def test_a_zero_schedule_timeout_still_means_no_timeout(
    session: AsyncSession,
    svc_workspace: Workspace,
    svc_role: Role,
    triggers: TriggersService,
    plan: _Plan,
    temporal: _Temporal,
    switch_backs: list[uuid.UUID],
    starts: _Starts,
) -> None:
    """As on the direct action: zero sets no execution timeout at all."""
    fired = await _schedule_with_targets(
        session, svc_workspace, svc_role, triggers, timeout=0
    )

    await starter.start_schedule_targets(fired.input)

    by_workflow = {w["target"].workflow_id: w for w in starts.workflows}
    # A zero timedelta: the executions service then sets none.
    assert by_workflow[fired.setup.own]["execution_timeout"] == timedelta(0)
    assert by_workflow[fired.setup.other]["execution_timeout"] is None


async def test_runs_wait_for_the_trigger_link_attribute(
    session: AsyncSession,
    svc_workspace: Workspace,
    svc_role: Role,
    triggers: TriggersService,
    plan: _Plan,
    temporal: _Temporal,
    switch_backs: list[uuid.UUID],
    starts: _Starts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without TracecatTriggerId the runs would be missing from the schedule."""
    fired = await _schedule_with_targets(session, svc_workspace, svc_role, triggers)
    unregistered = AsyncMock(return_value=False)
    monkeypatch.setattr(starter, "trigger_id_registered", unregistered)
    monkeypatch.setattr(schedule_handler, "trigger_id_registered", unregistered)

    with pytest.raises(RuntimeError, match="TracecatTriggerId"):
        await starter.start_schedule_targets(fired.input)
    assert starts.workflows == []
    with pytest.raises(TriggerError) as e:
        await triggers.create_binding(
            fired.setup.trigger_id, _bind_agent(fired.setup.preset)
        )
    assert e.value.code is TriggerErrorCode.CONFLICT


async def test_a_retried_fire_starts_nothing_twice(
    session: AsyncSession,
    svc_workspace: Workspace,
    svc_role: Role,
    triggers: TriggersService,
    plan: _Plan,
    temporal: _Temporal,
    switch_backs: list[uuid.UUID],
    starts: _Starts,
) -> None:
    """A failed start fails the attempt after every target was tried.

    The retry derives the same run IDs, so what already started is rejected
    as a duplicate.
    """
    fired = await _schedule_with_targets(session, svc_workspace, svc_role, triggers)
    starts.fail_binding = fired.other_binding

    with pytest.raises(RuntimeError, match="failed to start"):
        await starter.start_schedule_targets(fired.input)
    assert len(starts.runs) == 1
    assert len(starts.turns) == 1

    starts.fail_binding = None
    await starter.start_schedule_targets(fired.input)

    # Each workflow target ran once: the retry's start of the one that had
    # started was rejected as a duplicate.
    key = "2026-12-01T09:00:00+00:00"
    assert starts.runs == {
        trigger_exec_id(fired.setup.own_binding, key, fired.setup.own),
        trigger_exec_id(fired.other_binding, key, fired.setup.other),
    }
    assert len(starts.workflows) == 3
    # The agent was asked twice with the same session and request IDs: one turn.
    assert len(starts.agents) == 2
    assert starts.turns == {(trigger_run_uuid(fired.agent_binding, key), key)}


async def test_without_the_feature_a_fire_starts_its_own_workflow_only(
    session: AsyncSession,
    svc_workspace: Workspace,
    svc_role: Role,
    triggers: TriggersService,
    plan: _Plan,
    temporal: _Temporal,
    switch_backs: list[uuid.UUID],
    starts: _Starts,
) -> None:
    """Decision 2a: the other targets stop, and resume when it is back."""
    fired = await _schedule_with_targets(session, svc_workspace, svc_role, triggers)
    starts.entitled = False

    assert await starter.start_schedule_targets(fired.input) == 1
    assert [w["target"].workflow_id for w in starts.workflows] == [fired.setup.own]
    assert starts.agents == []

    starts.entitled = True
    later = fired.input.model_copy(
        update={"scheduled_at": fired.input.scheduled_at + timedelta(minutes=1)}
    )
    assert await starter.start_schedule_targets(later) == 3


async def test_an_offline_trigger_or_binding_starts_nothing_for_it(
    session: AsyncSession,
    svc_workspace: Workspace,
    svc_role: Role,
    triggers: TriggersService,
    plan: _Plan,
    temporal: _Temporal,
    switch_backs: list[uuid.UUID],
    starts: _Starts,
) -> None:
    fired = await _schedule_with_targets(session, svc_workspace, svc_role, triggers)
    await triggers.update_binding(
        fired.setup.trigger_id,
        fired.agent_binding,
        TriggerBindingUpdate(status=TriggerStatus.OFFLINE),
    )
    assert await starter.start_schedule_targets(fired.input) == 2
    assert starts.agents == []

    await session.execute(
        update(Trigger)
        .where(Trigger.id == fired.setup.trigger_id)
        .values(status=TriggerStatus.OFFLINE.value)
    )
    await session.commit()
    starts.workflows.clear()
    assert await starter.start_schedule_targets(fired.input) == 0
    assert starts.workflows == []


def test_the_occurrence_key_is_the_scheduled_time_in_utc() -> None:
    eastern = datetime(2026, 11, 30, 23, 0, tzinfo=timezone(timedelta(hours=-5)))
    assert starter.occurrence_key(eastern) == "2026-12-01T04:00:00+00:00"
    assert (
        starter.occurrence_key(datetime(2026, 12, 1, 4, 0))
        == "2026-12-01T04:00:00+00:00"
    )


async def test_a_schedule_sync_takes_the_trigger_config_lock_first(
    session: AsyncSession,
    svc_workspace: Workspace,
    svc_role: Role,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Binding writes take it first too, so a sync can't deadlock with one."""
    keys: list[int] = []
    real_lock = db_locks.pg_advisory_xact_lock

    async def _recording(session: AsyncSession, key: int) -> None:
        keys.append(key)
        await real_lock(session, key)

    monkeypatch.setattr(db_locks, "pg_advisory_xact_lock", _recording)
    importer = WorkflowImportService(session, role=svc_role)

    await importer.import_workflows([], sync_schedules=False)
    assert keys == []
    await importer.import_workflows([], sync_schedules=True)
    assert keys == [
        derive_lock_key_from_parts("tracecat.triggers.config", str(svc_workspace.id))
    ]
