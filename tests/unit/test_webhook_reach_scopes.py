"""Every path that lets requests reach a webhook's other targets checks scopes.

A webhook with wait mode off starts every online target on each request. Any
write that lets a request through that would not have got through before
(turning the webhook on, loosening its request rules, a new or deleted API
key, a Git sync, the own workflow's first publish) must need the right to run
those targets, as adding them does. A webhook with only its own workflow is
unchanged: ``workflow:update`` alone still does all of it.

Each case runs twice: against a webhook with an extra agent target, refused
for a caller without ``agent:execute``; and against a webhook with only its
own workflow, allowed for that same caller.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.db.models import AgentPreset, Webhook, Workflow
from tracecat.dsl.common import DSLInput
from tracecat.exceptions import ScopeDeniedError
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.enums import TriggerKind, TriggerStatus, TriggerTargetType
from tracecat.triggers.handlers import webhook as webhook_handler
from tracecat.triggers.schemas import (
    AgentBindingTarget,
    TriggerBindingCreate,
    TriggerCreate,
    TriggerUpdate,
    WebhookTriggerConfig,
)
from tracecat.triggers.service import TriggersService
from tracecat.webhooks import service as webhook_service
from tracecat.webhooks.schemas import WebhookUpdate
from tracecat.workflow.management import router as workflow_router
from tracecat.workflow.management.definitions import WorkflowDefinitionsService
from tracecat.workflow.management.management import WorkflowsManagementService
from tracecat.workflow.store.import_service import WorkflowImportService
from tracecat.workflow.store.schemas import RemoteWebhook

pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.anyio]


@pytest.fixture(autouse=True)
def entitled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every plan feature on: the checks under test are scopes, not plans."""

    async def _has(_: TriggersService, __: Entitlement) -> bool:
        return True

    async def _org_has(*_: Any, **__: Any) -> bool:
        return True

    monkeypatch.setattr(TriggersService, "has_entitlement", _has)
    monkeypatch.setattr(webhook_service, "is_org_entitled", _org_has)
    monkeypatch.setattr(webhook_handler, "is_org_entitled", _org_has)


@dataclass
class Hook:
    """A webhook trigger on its own workflow; ``extra`` adds an agent target."""

    trigger_id: uuid.UUID
    workflow_id: uuid.UUID


async def _hook(
    session: AsyncSession, admin: Role, *, extra: bool, offline: bool = False
) -> Hook:
    workspace_id = admin.workspace_id
    assert workspace_id is not None
    workflow = Workflow(
        workspace_id=workspace_id, title="Intake", description="", version=1
    )
    session.add(workflow)
    await session.flush()
    session.add(Webhook(workspace_id=workspace_id, workflow_id=workflow.id))
    await session.commit()
    workflow_id = workflow.id
    triggers = TriggersService(session, admin)
    created = await triggers.create_trigger(
        TriggerCreate(
            name="Alerts",
            status=TriggerStatus.ONLINE,
            config=WebhookTriggerConfig(
                kind=TriggerKind.WEBHOOK,
                workflow_id=WorkflowUUID.new(workflow_id),
                awaitable=not extra,
            ),
        )
    )
    trigger_id = created.id
    if extra:
        preset = AgentPreset(
            workspace_id=workspace_id,
            name="Triage",
            slug=f"triage-{uuid.uuid4().hex[:8]}",
            model_name="m",
            model_provider="p",
        )
        session.add(preset)
        await session.commit()
        await triggers.create_binding(
            trigger_id,
            TriggerBindingCreate(
                target=AgentBindingTarget(
                    type=TriggerTargetType.AGENT,
                    agent_preset_id=preset.id,
                    instruction="Triage the alert.",
                )
            ),
        )
    if offline:
        await triggers.update_trigger(
            trigger_id, TriggerUpdate(status=TriggerStatus.OFFLINE)
        )
    return Hook(trigger_id=trigger_id, workflow_id=workflow_id)


def _webhook_update(**values: Any) -> Callable[..., Awaitable[object]]:
    async def _call(session: AsyncSession, role: Role, admin: Role, hook: Hook) -> None:
        del admin
        await webhook_service.update_webhook(
            role=role,
            session=session,
            workflow_id=WorkflowUUID.new(hook.workflow_id),
            params=WebhookUpdate.model_validate(values),
        )

    return _call


def _trigger_update(
    status: TriggerStatus | None = None, **config: Any
) -> Callable[..., Awaitable[object]]:
    async def _call(session: AsyncSession, role: Role, admin: Role, hook: Hook) -> None:
        del admin
        await TriggersService(session, role).update_trigger(
            hook.trigger_id,
            TriggerUpdate(
                status=status,
                config=WebhookTriggerConfig(
                    kind=TriggerKind.WEBHOOK,
                    workflow_id=WorkflowUUID.new(hook.workflow_id),
                    **config,
                )
                if config
                else None,
            ),
        )

    return _call


async def _key_create(
    session: AsyncSession, role: Role, admin: Role, hook: Hook
) -> None:
    del admin
    await workflow_router.generate_webhook_api_key(
        role=role, session=session, workflow_id=WorkflowUUID.new(hook.workflow_id)
    )


async def _key_rotate(
    session: AsyncSession, role: Role, admin: Role, hook: Hook
) -> None:
    await _key_create(session, admin, admin, hook)
    await _key_create(session, role, admin, hook)


async def _key_delete(
    session: AsyncSession, role: Role, admin: Role, hook: Hook
) -> None:
    workflow_id = WorkflowUUID.new(hook.workflow_id)
    await _key_create(session, admin, admin, hook)
    await workflow_router.revoke_webhook_api_key(
        role=admin, session=session, workflow_id=workflow_id
    )
    await workflow_router.delete_webhook_api_key(
        role=role, session=session, workflow_id=workflow_id
    )


def _sync(**remote: Any) -> Callable[..., Awaitable[object]]:
    async def _call(session: AsyncSession, role: Role, admin: Role, hook: Hook) -> None:
        del admin
        workflow = await session.scalar(
            select(Workflow).where(Workflow.id == hook.workflow_id)
        )
        assert workflow is not None
        await session.refresh(workflow, ["webhook"])
        service = WorkflowImportService(session=session, role=role)
        await service._update_webhook(workflow, RemoteWebhook(**remote))

    return _call


async def _first_publish(
    session: AsyncSession, role: Role, admin: Role, hook: Hook
) -> None:
    del admin
    await session.execute(
        update(Workflow).where(Workflow.id == hook.workflow_id).values(version=None)
    )
    await session.commit()
    service = WorkflowsManagementService(session=session, role=role)
    await service.publish_workflow(WorkflowUUID.new(hook.workflow_id))


async def _first_definition(
    session: AsyncSession, role: Role, admin: Role, hook: Hook
) -> None:
    """Every definition is made here: publish, Git sync, import, from a file."""
    del admin
    dsl = DSLInput.model_validate(
        {
            "title": "Intake",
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
    await WorkflowDefinitionsService(
        session=session, role=role
    ).create_workflow_definition(WorkflowUUID.new(hook.workflow_id), dsl)


# (path id, webhook starts offline, call)
PATHS: list[tuple[str, bool, Callable[..., Awaitable[object]]]] = [
    ("webhook_page_turn_on", True, _webhook_update(status="online")),
    ("webhook_page_allowlist", False, _webhook_update(allowlisted_cidrs=[])),
    ("webhook_page_methods", False, _webhook_update(methods=["GET", "POST"])),
    ("webhook_page_headers", False, _webhook_update(include_headers=True)),
    ("triggers_tab_turn_on", True, _trigger_update(status=TriggerStatus.ONLINE)),
    (
        "triggers_tab_settings",
        False,
        _trigger_update(allowlisted_cidrs=[]),
    ),
    ("api_key_create", False, _key_create),
    ("api_key_rotate", False, _key_rotate),
    ("api_key_delete", False, _key_delete),
    ("git_sync_turn_on", True, _sync(methods=["POST"], status="online")),
    (
        "git_sync_rules",
        False,
        _sync(methods=["GET", "POST"], status="online"),
    ),
    ("first_publish", False, _first_publish),
    ("first_definition", False, _first_definition),
]


def _without(role: Role, *scopes: str) -> Role:
    return role.model_copy(
        update={"scopes": frozenset(role.scopes or ()) - set(scopes)}
    )


@pytest.mark.parametrize(
    ("path", "offline", "call"), PATHS, ids=[path for path, _, _ in PATHS]
)
async def test_a_path_that_lets_requests_reach_other_targets_needs_their_scope(
    session: AsyncSession,
    svc_role: Role,
    path: str,
    offline: bool,
    call: Callable[..., Awaitable[object]],
) -> None:
    del path
    hook = await _hook(session, svc_role, extra=True, offline=offline)

    with pytest.raises(ScopeDeniedError):
        await call(session, _without(svc_role, "agent:execute"), svc_role, hook)


@pytest.mark.parametrize(
    ("path", "offline", "call"), PATHS, ids=[path for path, _, _ in PATHS]
)
async def test_a_webhook_with_only_its_own_workflow_is_unchanged(
    session: AsyncSession,
    svc_role: Role,
    path: str,
    offline: bool,
    call: Callable[..., Awaitable[object]],
) -> None:
    """The same caller, without ``agent:execute``, does all of it, as today."""
    del path
    hook = await _hook(session, svc_role, extra=False, offline=offline)

    await call(session, _without(svc_role, "agent:execute"), svc_role, hook)
