"""The "targets changed" hooks of ``TriggersService``.

Schedules, webhooks and case triggers still refuse every binding change
(``_FIXED_TARGET_BY_KIND``), so the hooks are not reached through the API
yet. These tests lift that refusal, as the later changes that let each kind
start more targets will, and check what the shared seam already enforces: a
trigger's own workflow stays bound, other targets need ``trigger_targets``,
and a hook that raises refuses the change.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Awaitable, Callable, Iterator
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.db.models import (
    CaseTrigger,
    Trigger,
    TriggerBinding,
    Webhook,
    Workflow,
    Workspace,
)
from tracecat.exceptions import EntitlementRequired
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.tiers.enums import Entitlement
from tracecat.triggers import service as trigger_service
from tracecat.triggers.enums import (
    BindingChange,
    TriggerErrorCode,
    TriggerKind,
    TriggerStatus,
    TriggerTargetType,
)
from tracecat.triggers.exceptions import TriggerError
from tracecat.triggers.schemas import (
    CaseEventTriggerConfig,
    ScheduleTriggerConfig,
    TriggerBindingCreate,
    TriggerBindingUpdate,
    TriggerConfig,
    TriggerCreate,
    WebhookTriggerConfig,
    WorkflowBindingTarget,
)
from tracecat.triggers.service import TriggersService
from tracecat.triggers.types import TargetsChange
from tracecat.workflow.schedules import bridge

pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.anyio]

_HOOK_BY_KIND = {
    TriggerKind.SCHEDULE: "_schedule_targets_changed",
    TriggerKind.WEBHOOK: "_webhook_targets_changed",
    TriggerKind.CASE_TRIGGER: "_case_trigger_targets_changed",
}


class _Entitlements:
    """Every plan feature on, except ``trigger_targets`` until granted."""

    def __init__(self) -> None:
        self.trigger_targets = False


@pytest.fixture
def entitlements(monkeypatch: pytest.MonkeyPatch) -> _Entitlements:
    state = _Entitlements()

    async def _has(_: TriggersService, entitlement: Entitlement) -> bool:
        if entitlement == Entitlement.TRIGGER_TARGETS:
            return state.trigger_targets
        return True

    monkeypatch.setattr(TriggersService, "has_entitlement", _has)
    return state


@pytest.fixture(autouse=True)
def unfixed_targets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let binding writes through to the hooks, as each kind's change will."""
    monkeypatch.setattr(trigger_service, "_FIXED_TARGET_BY_KIND", {})


@pytest.fixture(autouse=True)
def temporal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Schedules call the bridge after commit; nothing reaches Temporal."""

    async def _create(*, schedule_id: uuid.UUID, **_: Any) -> Any:
        return SimpleNamespace(id=str(schedule_id))

    async def _noop(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(bridge, "create_schedule", _create)
    monkeypatch.setattr(bridge, "update_schedule", _noop)
    monkeypatch.setattr(bridge, "delete_schedule", _noop)


@pytest.fixture
def hook_calls(monkeypatch: pytest.MonkeyPatch) -> list[TargetsChange]:
    """Record every kind hook call."""
    calls: list[TargetsChange] = []

    async def _record(_: TriggersService, __: Trigger, change: TargetsChange) -> None:
        calls.append(change)

    for name in _HOOK_BY_KIND.values():
        monkeypatch.setattr(TriggersService, name, _record)
    return calls


@pytest.fixture
def triggers(session: AsyncSession, svc_role: Role) -> TriggersService:
    return TriggersService(session, svc_role)


async def _add_workflow(session: AsyncSession, workspace_id: uuid.UUID) -> uuid.UUID:
    """A saved workflow with its webhook and offline case trigger."""
    workflow = Workflow(
        workspace_id=workspace_id, title="Intake", description="", version=1
    )
    session.add(workflow)
    await session.flush()
    session.add(Webhook(workspace_id=workspace_id, workflow_id=workflow.id))
    session.add(
        CaseTrigger(
            workspace_id=workspace_id,
            workflow_id=workflow.id,
            status="offline",
            event_types=[],
            tag_filters=[],
        )
    )
    await session.commit()
    return workflow.id


def _config(kind: TriggerKind, workflow_id: uuid.UUID) -> TriggerConfig:
    wf_id = WorkflowUUID.new(workflow_id)
    match kind:
        case TriggerKind.SCHEDULE:
            return ScheduleTriggerConfig(
                kind=kind, workflow_id=wf_id, every=timedelta(hours=1)
            )
        case TriggerKind.WEBHOOK:
            return WebhookTriggerConfig(kind=kind, workflow_id=wf_id)
        case TriggerKind.CASE_TRIGGER:
            return CaseEventTriggerConfig(kind=kind, workflow_id=wf_id)
    raise AssertionError(kind)


async def _trigger(
    session: AsyncSession, triggers: TriggersService, kind: TriggerKind
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """A trigger of ``kind`` on its own workflow, and another workflow.

    Returns the trigger ID, its own workflow binding's ID and the other
    workflow's ID.
    """
    workspace_id = triggers.workspace_id
    own = await _add_workflow(session, workspace_id)
    other = await _add_workflow(session, workspace_id)
    created = await triggers.create_trigger(
        TriggerCreate(
            name=f"{kind} trigger",
            status=TriggerStatus.OFFLINE,
            config=_config(kind, own),
        )
    )
    trigger_id = created.id
    [binding] = (await triggers.get_trigger(trigger_id)).bindings
    assert binding.target_id == own
    return trigger_id, binding.id, other


async def _bindings(
    session: AsyncSession, trigger_id: uuid.UUID
) -> list[tuple[uuid.UUID | None, str]]:
    rows = await session.execute(
        select(TriggerBinding.workflow_id, TriggerBinding.status)
        .where(TriggerBinding.trigger_id == trigger_id)
        .order_by(TriggerBinding.created_at)
        .execution_options(populate_existing=True)
    )
    return [(workflow_id, status) for workflow_id, status in rows.tuples()]


def _bind(workflow_id: uuid.UUID) -> TriggerBindingCreate:
    return TriggerBindingCreate(
        target=WorkflowBindingTarget(
            type=TriggerTargetType.WORKFLOW,
            workflow_id=WorkflowUUID.new(workflow_id),
        )
    )


_KINDS = pytest.mark.parametrize("kind", list(_HOOK_BY_KIND))


@contextlib.contextmanager
def _refused_without_trigger_targets(kind: TriggerKind) -> Iterator[None]:
    """How a kind refuses a live target change without ``trigger_targets``.

    A schedule keeps the refusal it gave before it could start other targets;
    other kinds name the missing plan feature.
    """
    if kind is TriggerKind.SCHEDULE:
        with pytest.raises(TriggerError, match="runs its schedule's workflow only"):
            yield
        return
    with pytest.raises(EntitlementRequired) as e:
        yield
    assert e.value.entitlement == Entitlement.TRIGGER_TARGETS.value


@_KINDS
async def test_the_own_workflow_target_cannot_be_changed_or_removed(
    session: AsyncSession,
    triggers: TriggersService,
    entitlements: _Entitlements,
    hook_calls: list[TargetsChange],
    kind: TriggerKind,
) -> None:
    entitlements.trigger_targets = True
    trigger_id, own_binding_id, _ = await _trigger(session, triggers, kind)
    before = await _bindings(session, trigger_id)

    refused: list[Callable[[], Awaitable[object]]] = [
        lambda: triggers.update_binding(
            trigger_id,
            own_binding_id,
            TriggerBindingUpdate(status=TriggerStatus.OFFLINE),
        ),
        lambda: triggers.delete_binding(trigger_id, own_binding_id),
    ]
    for call in refused:
        with pytest.raises(TriggerError) as e:
            await call()
        assert e.value.code is TriggerErrorCode.INVALID

    assert await _bindings(session, trigger_id) == before
    assert hook_calls == []


@_KINDS
async def test_another_target_needs_trigger_targets_to_start(
    session: AsyncSession,
    triggers: TriggersService,
    entitlements: _Entitlements,
    hook_calls: list[TargetsChange],
    kind: TriggerKind,
) -> None:
    trigger_id, _, other = await _trigger(session, triggers, kind)
    before = await _bindings(session, trigger_id)

    with _refused_without_trigger_targets(kind):
        await triggers.create_binding(trigger_id, _bind(other))
    assert await _bindings(session, trigger_id) == before
    assert hook_calls == []

    entitlements.trigger_targets = True
    binding = await triggers.create_binding(trigger_id, _bind(other))
    binding_id = binding.id
    # Bindings made in quick succession can share a created_at.
    assert sorted(await _bindings(session, trigger_id), key=str) == sorted(
        [*before, (other, "online")], key=str
    )
    assert hook_calls == [
        TargetsChange(
            trigger_id=trigger_id,
            kind=kind,
            binding_id=binding_id,
            change=BindingChange.CREATED,
            target_type=TriggerTargetType.WORKFLOW,
            workflow_id=other,
            makes_live=True,
        )
    ]


@_KINDS
async def test_without_trigger_targets_other_targets_can_still_stop(
    session: AsyncSession,
    triggers: TriggersService,
    entitlements: _Entitlements,
    hook_calls: list[TargetsChange],
    kind: TriggerKind,
) -> None:
    """Turning a target off or removing it never needs the plan feature."""
    entitlements.trigger_targets = True
    trigger_id, _, other = await _trigger(session, triggers, kind)
    binding_id = (await triggers.create_binding(trigger_id, _bind(other))).id
    entitlements.trigger_targets = False

    await triggers.update_binding(
        trigger_id, binding_id, TriggerBindingUpdate(status=TriggerStatus.OFFLINE)
    )
    with _refused_without_trigger_targets(kind):
        await triggers.update_binding(
            trigger_id, binding_id, TriggerBindingUpdate(status=TriggerStatus.ONLINE)
        )
    await triggers.delete_binding(trigger_id, binding_id)

    assert [(c.change, c.makes_live) for c in hook_calls] == [
        (BindingChange.CREATED, True),
        (BindingChange.UPDATED, False),
        (BindingChange.DELETED, False),
    ]
    assert other not in {w for w, _ in await _bindings(session, trigger_id)}


@_KINDS
async def test_a_kind_hook_that_raises_refuses_the_change(
    session: AsyncSession,
    triggers: TriggersService,
    entitlements: _Entitlements,
    monkeypatch: pytest.MonkeyPatch,
    kind: TriggerKind,
) -> None:
    entitlements.trigger_targets = True
    trigger_id, _, other = await _trigger(session, triggers, kind)
    before = await _bindings(session, trigger_id)

    async def _refuse(_: TriggersService, __: Trigger, ___: TargetsChange) -> None:
        raise TriggerError(TriggerErrorCode.INVALID, "refused by the kind")

    monkeypatch.setattr(TriggersService, _HOOK_BY_KIND[kind], _refuse)
    with pytest.raises(TriggerError, match="refused by the kind"):
        await triggers.create_binding(trigger_id, _bind(other))

    assert await _bindings(session, trigger_id) == before


async def test_object_storage_bindings_skip_the_targets_checks(
    session: AsyncSession,
    svc_workspace: Workspace,
    triggers: TriggersService,
    entitlements: _Entitlements,
    hook_calls: list[TargetsChange],
) -> None:
    """An object storage trigger starts any targets under its own feature."""
    trigger = Trigger(
        workspace_id=svc_workspace.id,
        kind=TriggerKind.OBJECT_STORAGE.value,
        name="Uploads",
        status="offline",
    )
    session.add(trigger)
    await session.commit()
    trigger_id = trigger.id
    workflow_id = await _add_workflow(session, svc_workspace.id)

    binding_id = (await triggers.create_binding(trigger_id, _bind(workflow_id))).id
    await triggers.update_binding(
        trigger_id, binding_id, TriggerBindingUpdate(status=TriggerStatus.OFFLINE)
    )
    await triggers.delete_binding(trigger_id, binding_id)

    assert hook_calls == []
    assert await _bindings(session, trigger_id) == []


async def test_a_trigger_without_its_settings_row_refuses_target_changes(
    session: AsyncSession,
    triggers: TriggersService,
    entitlements: _Entitlements,
    hook_calls: list[TargetsChange],
) -> None:
    """The own workflow check fails closed when it cannot find the settings."""
    entitlements.trigger_targets = True
    trigger_id, _, other = await _trigger(session, triggers, TriggerKind.WEBHOOK)
    binding_id = (await triggers.create_binding(trigger_id, _bind(other))).id
    await session.execute(
        update(Webhook).where(Webhook.trigger_id == trigger_id).values(trigger_id=None)
    )
    await session.commit()
    hook_calls.clear()

    with pytest.raises(TriggerError) as e:
        await triggers.delete_binding(trigger_id, binding_id)
    assert e.value.code is TriggerErrorCode.NOT_FOUND

    assert other in {w for w, _ in await _bindings(session, trigger_id)}
    assert hook_calls == []
