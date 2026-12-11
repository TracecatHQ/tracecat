"""Case triggers as ``case_trigger`` triggers: every entry point writes the
same rows."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.audit.enums import AuditEventStatus
from tracecat.audit.service import AuditService
from tracecat.auth.types import Role
from tracecat.authz.scopes import VIEWER_SCOPES
from tracecat.cases.enums import CaseEventType
from tracecat.db.models import (
    AgentPreset,
    CaseTag,
    CaseTrigger,
    Trigger,
    TriggerBinding,
    Webhook,
    Workflow,
    WorkflowDefinition,
    Workspace,
)
from tracecat.dsl.common import DSLInput
from tracecat.exceptions import (
    EntitlementRequired,
    ScopeDeniedError,
    TracecatNotFoundError,
)
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.pagination import PageParams
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.enums import (
    TriggerErrorCode,
    TriggerKind,
    TriggerStatus,
    TriggerTargetType,
)
from tracecat.triggers.exceptions import TriggerError
from tracecat.triggers.schemas import (
    AgentBindingTarget,
    CaseEventTriggerConfig,
    CaseEventTriggerConfigRead,
    TriggerBindingCreate,
    TriggerBindingUpdate,
    TriggerCreate,
    TriggerUpdate,
    WorkflowBindingTarget,
)
from tracecat.triggers.service import TriggersService
from tracecat.workflow.case_triggers.schemas import CaseTriggerUpdate
from tracecat.workflow.case_triggers.service import (
    CaseTriggersService,
)

pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.anyio]

_CLOSED = [CaseEventType.CASE_CLOSED]


def _definition() -> dict[str, Any]:
    dsl = DSLInput.model_validate(
        {
            "title": "Runnable workflow",
            "description": "Test workflow",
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


async def _add_workflow(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    title: str,
    *,
    published: bool = True,
) -> SimpleNamespace:
    """A workflow with its webhook and offline case trigger, as plain values.

    Every workflow gets both rows at creation; most stay offline. A service
    rolls the session back on a refused request, which expires loaded rows;
    reading them afterwards would need IO outside the loop.
    """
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
                content=_definition(),
            )
        )
    session.add(Webhook(workspace_id=workspace_id, workflow_id=workflow.id))
    row = CaseTrigger(
        workspace_id=workspace_id,
        workflow_id=workflow.id,
        status="offline",
        event_types=[],
        tag_filters=[],
    )
    session.add(row)
    await session.commit()
    return SimpleNamespace(
        id=workflow.id,
        workspace_id=workspace_id,
        title=title,
        case_trigger_id=row.id,
    )


@pytest.fixture
async def workflow(session: AsyncSession, svc_workspace: Workspace) -> SimpleNamespace:
    return await _add_workflow(session, svc_workspace.id, "Closed cases")


@pytest.fixture
def triggers(session: AsyncSession, svc_role: Role) -> TriggersService:
    return TriggersService(session, svc_role)


def _config(workflow: SimpleNamespace, **settings: Any) -> CaseEventTriggerConfig:
    return CaseEventTriggerConfig(
        kind=TriggerKind.CASE_TRIGGER,
        workflow_id=WorkflowUUID.new(workflow.id),
        **settings,
    )


def _case_triggers(session: AsyncSession, role: Role) -> CaseTriggersService:
    return CaseTriggersService(session, role=role)


async def _case_trigger(
    session: AsyncSession, workflow: SimpleNamespace
) -> CaseTrigger:
    row = await session.scalar(
        select(CaseTrigger)
        .where(CaseTrigger.workflow_id == workflow.id)
        .execution_options(populate_existing=True)
    )
    assert row is not None
    return row


async def _rows(
    session: AsyncSession, trigger_id: uuid.UUID
) -> tuple[Trigger, list[TriggerBinding]]:
    fresh = {"populate_existing": True}
    trigger = await session.scalar(
        select(Trigger).where(Trigger.id == trigger_id).execution_options(**fresh)
    )
    assert trigger is not None
    bindings = list(
        await session.scalars(
            select(TriggerBinding)
            .where(TriggerBinding.trigger_id == trigger_id)
            .execution_options(**fresh)
        )
    )
    return trigger, bindings


async def _count(session: AsyncSession, table: str, workspace_id: uuid.UUID) -> int:
    result = await session.execute(
        text(f'SELECT count(*) FROM "{table}" WHERE workspace_id = :ws'),
        {"ws": workspace_id},
    )
    return result.scalar_one()


# ----- The Triggers tab -----


async def test_a_case_trigger_becomes_a_trigger_once(
    triggers: TriggersService, workflow: SimpleNamespace
) -> None:
    await triggers.create_trigger(TriggerCreate(name="a", config=_config(workflow)))
    with pytest.raises(TriggerError) as refused:
        await triggers.create_trigger(TriggerCreate(name="b", config=_config(workflow)))
    assert refused.value.code is TriggerErrorCode.CONFLICT


async def test_online_needs_event_types_and_a_published_workflow(
    session: AsyncSession,
    svc_workspace: Workspace,
    triggers: TriggersService,
    workflow: SimpleNamespace,
) -> None:
    with pytest.raises(TriggerError) as no_events:
        await triggers.create_trigger(
            TriggerCreate(
                name="a", config=_config(workflow), status=TriggerStatus.ONLINE
            )
        )
    assert no_events.value.code is TriggerErrorCode.INVALID
    assert "event_types" in str(no_events.value)

    # The refusal rolled the session back; loaded rows are expired.
    draft = await _add_workflow(
        session, workflow.workspace_id, "Draft", published=False
    )
    with pytest.raises(TriggerError, match="Publish the workflow") as unpublished:
        await triggers.create_trigger(
            TriggerCreate(
                name="b",
                config=_config(draft, event_types=_CLOSED),
                status=TriggerStatus.ONLINE,
            )
        )
    assert unpublished.value.code is TriggerErrorCode.INVALID
    assert await _count(session, "trigger", workflow.workspace_id) == 0

    with pytest.raises(TriggerError) as missing_tag:
        await triggers.create_trigger(
            TriggerCreate(name="c", config=_config(workflow, tag_filters=["nope"]))
        )
    assert missing_tag.value.code is TriggerErrorCode.NOT_FOUND
    assert "nope" in str(missing_tag.value)


async def test_a_config_sets_only_the_settings_it_names(
    session: AsyncSession, triggers: TriggersService, workflow: SimpleNamespace
) -> None:
    created = await triggers.create_trigger(
        TriggerCreate(name="a", config=_config(workflow, event_types=_CLOSED))
    )
    created_id = created.id

    await triggers.update_trigger(
        created_id,
        TriggerUpdate(
            name="renamed", config=_config(workflow), status=TriggerStatus.ONLINE
        ),
    )

    row = await _case_trigger(session, workflow)
    assert (row.status, row.event_types) == ("online", ["case_closed"])
    trigger, _ = await _rows(session, created_id)
    assert (trigger.name, trigger.status) == ("renamed", "online")

    await triggers.update_trigger(
        created_id,
        TriggerUpdate(
            config=_config(
                workflow,
                event_types=[CaseEventType.CASE_CREATED, CaseEventType.CASE_CLOSED],
            )
        ),
    )
    assert (await _case_trigger(session, workflow)).event_types == [
        "case_created",
        "case_closed",
    ]


async def test_an_update_without_tags_keeps_the_row_filters(
    session: AsyncSession, svc_role: Role, workflow: SimpleNamespace
) -> None:
    """Tags resolve before the case trigger row is locked (a tag rename holds
    its new ref while it rewrites case triggers), and an update that names no
    tags keeps the filters the locked row has."""
    session.add(
        CaseTag(
            workspace_id=workflow.workspace_id,
            name="phishing",
            ref="phishing",
            color=None,
        )
    )
    await session.commit()
    case_triggers = _case_triggers(session, svc_role)
    await case_triggers.update_case_trigger(
        WorkflowUUID.new(workflow.id),
        CaseTriggerUpdate(event_types=_CLOSED, tag_filters=["phishing"]),
    )

    await case_triggers.update_case_trigger(
        WorkflowUUID.new(workflow.id), CaseTriggerUpdate(status="online")
    )
    row = await _case_trigger(session, workflow)
    assert (row.status, row.tag_filters) == ("online", ["phishing"])

    # A missing tag still refuses, and nothing is written.
    with pytest.raises(TracecatNotFoundError, match="nope"):
        await case_triggers.update_case_trigger(
            WorkflowUUID.new(workflow.id),
            CaseTriggerUpdate(status="offline", tag_filters=["nope"]),
        )
    await session.rollback()
    row = await _case_trigger(session, workflow)
    assert (row.status, row.tag_filters) == ("online", ["phishing"])


async def test_a_case_trigger_cannot_move_to_another_workflow(
    session: AsyncSession,
    svc_workspace: Workspace,
    triggers: TriggersService,
    workflow: SimpleNamespace,
) -> None:
    other = await _add_workflow(session, svc_workspace.id, "Other")
    created = await triggers.create_trigger(
        TriggerCreate(name="a", config=_config(workflow))
    )
    with pytest.raises(TriggerError, match="workflow cannot change"):
        await triggers.update_trigger(created.id, TriggerUpdate(config=_config(other)))
    assert (await _case_trigger(session, other)).trigger_id is None


# ----- Bindings are fixed until case triggers read them -----


async def test_a_case_trigger_keeps_its_one_workflow_target(
    session: AsyncSession,
    svc_workspace: Workspace,
    triggers: TriggersService,
    workflow: SimpleNamespace,
) -> None:
    """Without ``trigger_targets`` no other target can be added, and the own
    workflow's target can never be changed or removed."""
    other = await _add_workflow(session, svc_workspace.id, "Other")
    preset = AgentPreset(
        workspace_id=svc_workspace.id,
        name="Triage",
        slug=f"triage-{uuid.uuid4().hex[:8]}",
        model_name="m",
        model_provider="p",
    )
    session.add(preset)
    await session.commit()
    preset_id = preset.id
    created = await triggers.create_trigger(
        TriggerCreate(name="a", config=_config(workflow))
    )
    created_id = created.id
    [binding] = (await triggers.get_trigger(created_id)).bindings

    needs_plan = [
        triggers.create_binding(
            created_id,
            TriggerBindingCreate(
                target=WorkflowBindingTarget(
                    type=TriggerTargetType.WORKFLOW,
                    workflow_id=WorkflowUUID.new(other.id),
                )
            ),
        ),
        triggers.create_binding(
            created_id,
            TriggerBindingCreate(
                target=AgentBindingTarget(
                    type=TriggerTargetType.AGENT,
                    agent_preset_id=preset_id,
                    instruction="Look",
                )
            ),
        ),
    ]
    for call in needs_plan:
        with pytest.raises(EntitlementRequired) as e:
            await call
        assert e.value.entitlement == Entitlement.TRIGGER_TARGETS.value
    refused = [
        triggers.update_binding(
            created_id,
            binding.id,
            TriggerBindingUpdate(status=TriggerStatus.OFFLINE),
        ),
        triggers.delete_binding(created_id, binding.id),
    ]
    for call in refused:
        with pytest.raises(TriggerError, match="always starts its own workflow"):
            await call

    _, bindings = await _rows(session, created_id)
    assert [(b.id, b.status) for b in bindings] == [(binding.id, "online")]


# ----- Scopes and the plan -----


async def test_reading_needs_the_scope_the_workflow_page_needs(
    session: AsyncSession,
    svc_role: Role,
    triggers: TriggersService,
    workflow: SimpleNamespace,
) -> None:
    created = await triggers.create_trigger(
        TriggerCreate(name="a", config=_config(workflow))
    )
    created_id = created.id

    viewer = TriggersService(
        session, svc_role.model_copy(update={"scopes": VIEWER_SCOPES})
    )
    read = await viewer.get_trigger(created_id)
    assert isinstance(read.config, CaseEventTriggerConfigRead)

    no_workflow_read = TriggersService(
        session,
        svc_role.model_copy(update={"scopes": frozenset({"trigger:read"})}),
    )
    assert (await no_workflow_read.list_triggers(PageParams(limit=10))).items == []
    with pytest.raises(ScopeDeniedError):
        await no_workflow_read.get_trigger(created_id)


async def test_the_tab_needs_the_case_trigger_scopes_too(
    session: AsyncSession,
    svc_role: Role,
    triggers: TriggersService,
    workflow: SimpleNamespace,
) -> None:
    """Changing a case trigger needs ``workflow:update`` on the workflow
    page; the tab is not a way around it."""
    created = await triggers.create_trigger(
        TriggerCreate(name="a", config=_config(workflow, event_types=_CLOSED))
    )
    created_id = created.id
    scopes = frozenset(
        {"trigger:read", "trigger:create", "trigger:update", "trigger:delete"}
        | {"workflow:read", "workflow:execute"}
    )
    limited = TriggersService(session, svc_role.model_copy(update={"scopes": scopes}))

    for call in (
        limited.update_trigger(created_id, TriggerUpdate(status=TriggerStatus.ONLINE)),
        limited.update_trigger(created_id, TriggerUpdate(name="renamed")),
        limited.delete_trigger(created_id),
    ):
        with pytest.raises(ScopeDeniedError):
            await call

    other = await _add_workflow(session, workflow.workspace_id, "Other")
    for missing in ("workflow:update", "workflow:execute"):
        refused = TriggersService(
            session,
            svc_role.model_copy(
                update={"scopes": (svc_role.scopes or frozenset()) - {missing}}
            ),
        )
        with pytest.raises(ScopeDeniedError):
            await refused.create_trigger(TriggerCreate(name="b", config=_config(other)))
    assert (await _case_trigger(session, other)).trigger_id is None
    trigger, _ = await _rows(session, created_id)
    assert (trigger.name, trigger.status) == ("a", "offline")


async def test_the_tab_writes_case_trigger_audit_records(
    monkeypatch: pytest.MonkeyPatch,
    triggers: TriggersService,
    workflow: SimpleNamespace,
) -> None:
    """An auditor filtering on case triggers sees changes made in the tab."""
    create_event = AsyncMock()
    monkeypatch.setattr(AuditService, "create_event", create_event)

    created = await triggers.create_trigger(
        TriggerCreate(name="a", config=_config(workflow, event_types=_CLOSED))
    )
    await triggers.update_trigger(
        created.id, TriggerUpdate(status=TriggerStatus.ONLINE)
    )
    await triggers.delete_trigger(created.id)

    case_trigger_events = [
        call.kwargs.get("data")
        for call in create_event.await_args_list
        if call.kwargs["resource_type"] == "case_trigger"
        and call.kwargs["status"] is AuditEventStatus.SUCCESS
    ]
    assert len(case_trigger_events) == 3
