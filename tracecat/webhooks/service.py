"""Webhook configuration writes.

A webhook that has been turned on is also a ``webhook`` trigger: a
``trigger`` row with one workflow binding, linked by ``webhook.trigger_id``,
so it shows in the Triggers tab. Every write here that turns a webhook on
gives it that row if it has none, in the same transaction; it keeps the row
when it goes offline. A database trigger on ``webhook`` deletes the row with
the webhook and copies every status change to it.

Writes wait only for the webhook row. Giving a webhook its trigger row also
needs a key-share lock on its workflow, which ``add_webhook_trigger`` takes
without waiting, because other writers take the two rows in either order: a
workflow delete removes the webhook first, an import locks the workflow
first. A write never waits while holding the other lock, so it cannot be
part of a deadlock.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, cast

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.audit.logger import (
    AuditEventDetails,
    audit_log,
)
from tracecat.auth.types import Role
from tracecat.authz.controls import check_scopes, require_scope
from tracecat.db.models import Trigger, TriggerBinding, Webhook, Workflow
from tracecat.exceptions import (
    EntitlementRequired,
    TracecatAuthorizationError,
    TracecatConflictError,
    TracecatNotFoundError,
)
from tracecat.identifiers import WorkflowID
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.managed_resources.guard import (
    ensure_unmanaged,
    hold_for_customer_write,
)
from tracecat.tiers.access import is_org_entitled
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.enums import TriggerKind, TriggerStatus, TriggerTargetType
from tracecat.triggers.extensions import execute_scope_for
from tracecat.webhooks.schemas import (
    WebhookCreate,
    WebhookTriggerUpdate,
    WebhookUpdate,
)
from tracecat.workspace_sync.enums import SyncResourceType

# The trigger name column is 255 characters; leave room for the suffix.
_TITLE_IN_NAME_MAX = 255 - len(" webhook")


def default_trigger_name(workflow_title: str | None) -> str:
    """The name a webhook's trigger gets when none is given.

    The workflow title plus " webhook", or "Webhook" for an untitled
    workflow. The migration backfill uses the same rule.
    """
    title = (workflow_title or "").strip()
    if not title:
        return "Webhook"
    return f"{title[:_TITLE_IN_NAME_MAX]} webhook"


@dataclass(frozen=True, slots=True)
class _LockedWebhook:
    workflow_title: str
    webhook: Webhook


async def _webhook_update_audit_details(
    *,
    role: Role,
    session: AsyncSession,
    workflow_id: WorkflowID,
    params: WebhookUpdate,
) -> AuditEventDetails:
    webhook = None
    if role.workspace_id is not None:
        webhook = await get_webhook(
            session,
            workspace_id=role.workspace_id,
            workflow_id=workflow_id,
        )
    return AuditEventDetails(
        resource_id=webhook.id if webhook is not None else None,
        data={
            "changed_fields": sorted(params.model_fields_set),
        },
    )


async def get_webhook(
    session: AsyncSession,
    workspace_id,
    workflow_id: WorkflowID,
) -> Webhook | None:
    statement = (
        select(Webhook)
        .where(
            Webhook.workspace_id == workspace_id,
            Webhook.workflow_id == workflow_id,
        )
        .order_by(Webhook.id)
    )
    result = await session.execute(statement)
    return result.scalars().first()


async def lock_webhook(
    session: AsyncSession, workspace_id: uuid.UUID, workflow_id: uuid.UUID
) -> tuple[str | None, Webhook | None]:
    """Lock a workflow's webhook until commit, and read the workflow's title.

    The webhook is read fresh, so a check against it (such as whether it has
    a trigger row yet) sees what a concurrent writer committed. The workflow
    row is not locked here (see ``add_webhook_trigger``).

    Returns:
        The workflow title (``None`` if there is no such workflow) and the
        webhook (``None`` if there is no such workflow or it has no webhook).
    """
    webhook = await session.scalar(
        select(Webhook)
        .where(Webhook.workspace_id == workspace_id, Webhook.workflow_id == workflow_id)
        .order_by(Webhook.id)
        .limit(1)
        .with_for_update(of=Webhook)
        .execution_options(populate_existing=True)
    )
    # The title column is NOT NULL, so None means no such workflow.
    title = await session.scalar(
        select(Workflow.title).where(
            Workflow.workspace_id == workspace_id, Workflow.id == workflow_id
        )
    )
    if title is None:
        return None, None
    return title, webhook


async def add_webhook_trigger(
    session: AsyncSession, webhook: Webhook, *, name: str
) -> uuid.UUID:
    """Give a webhook its ``webhook`` trigger row and its workflow binding.

    The binding is the webhook's workflow, the only target a webhook runs
    until webhooks start their targets through bindings. It is online even
    for an offline webhook, as for schedules: the trigger's status is what
    counts until bindings drive the runtime (step 2 must revisit this). The
    caller holds the webhook's lock (``lock_webhook``) and commits.

    Raises:
        TracecatConflictError: If another transaction holds the workflow (an
            import or a delete of it is in progress); retrying succeeds.
    """
    # The binding's foreign key needs a key-share lock on the workflow.
    # Writers take a workflow and its webhook in either order (an import
    # locks the workflow first, a delete removes the webhook first), so take
    # it without waiting: holding the webhook while waiting here could
    # deadlock. A workflow this transaction locked itself is not skipped.
    workflow_free = await session.scalar(
        select(Workflow.id)
        .where(
            Workflow.workspace_id == webhook.workspace_id,
            Workflow.id == webhook.workflow_id,
        )
        # read=True makes it FOR KEY SHARE; key_share alone is NO KEY UPDATE.
        .with_for_update(read=True, key_share=True, skip_locked=True)
    )
    if workflow_free is None:
        raise TracecatConflictError(
            "The workflow is being changed. Try turning its webhook on again."
        )
    trigger = Trigger(
        id=uuid.uuid4(),
        workspace_id=webhook.workspace_id,
        kind=TriggerKind.WEBHOOK.value,
        name=name,
        status=webhook.status,
    )
    session.add(trigger)
    # The binding's and the webhook's foreign keys need the row first.
    await session.flush()
    session.add(
        TriggerBinding(
            workspace_id=webhook.workspace_id,
            trigger_id=trigger.id,
            target_type=TriggerTargetType.WORKFLOW.value,
            workflow_id=webhook.workflow_id,
            status=TriggerStatus.ONLINE.value,
        )
    )
    webhook.trigger_id = trigger.id
    session.add(webhook)
    return trigger.id


WAIT_MODE_NEEDS_ONE_TARGET = (
    "Wait mode needs the webhook's own workflow to be its only target. Remove"
    " the other targets first."
)


async def _check_wait_mode_change(
    session: AsyncSession, role: Role, webhook: Webhook, awaitable: bool
) -> None:
    """Refuse a wait mode change the webhook's targets or plan do not allow.

    Turning wait mode off lets the webhook start other targets, so it needs
    ``trigger_targets``. Turning it on needs the own workflow's binding to be
    the trigger's only one: ``/wait`` answers with that one run. The caller
    holds the webhook's row lock, which ``TriggersService`` also takes before
    it adds a target to a webhook (``lock_trigger_webhook``), so the count
    here and that check cannot race.

    Raises:
        EntitlementRequired: Turning it off without ``trigger_targets``.
        TracecatConflictError: Turning it on with more than one binding.
    """
    if awaitable == webhook.awaitable:
        return
    if not awaitable:
        if role.organization_id is None or not await is_org_entitled(
            session, role.organization_id, Entitlement.TRIGGER_TARGETS
        ):
            raise EntitlementRequired(Entitlement.TRIGGER_TARGETS.value)
        return
    if webhook.trigger_id is None:
        return
    bindings = await session.scalar(
        select(func.count())
        .select_from(TriggerBinding)
        .where(
            TriggerBinding.workspace_id == webhook.workspace_id,
            TriggerBinding.trigger_id == webhook.trigger_id,
        )
    )
    if bindings is not None and bindings > 1:
        raise TracecatConflictError(WAIT_MODE_NEEDS_ONE_TARGET)


async def authorize_webhook_reach(
    session: AsyncSession,
    role: Role,
    webhook: Webhook,
    *,
    lock: bool = True,
    only_if_online: bool = False,
) -> None:
    """The one check for a change that lets requests reach a webhook's targets.

    Every write that can let a request through to a webhook that it would
    not have reached before, and so start the webhook's other targets, calls
    this first: turning the webhook on, loosening its methods, allowlist or
    headers, creating, rotating or deleting its API key, a Git sync that
    turns it on, and the first publish of its own workflow. The caller needs
    the right to run each of the webhook's other online targets, as adding
    or turning on those targets in the Triggers tab needs.

    The webhook's own workflow is left out: the workflow page has always
    turned it on with ``workflow:update`` alone. A webhook with wait mode on
    has no other live target, so it is not queried and today's path is
    unchanged.

    Args:
        lock: Re-read the webhook row ``FOR UPDATE`` first, the lock a wait
            mode change and a target add take, so a concurrent change is
            seen. Off only for a caller that already holds that lock, or that
            writes no webhook row (a publish; see its comment).
        only_if_online: Skip an offline webhook, which takes no requests;
            turning it on checks again.

    Raises:
        ScopeDeniedError: Without ``workflow:execute``, ``agent:execute``, or
            an installed trigger extension's declared ``execute_scope`` for a
            bound target of that type (an unrecognized/uninstalled extension
            target type fails closed to ``trigger:update``).
    """
    if lock:
        await session.refresh(webhook, with_for_update=True)
    if only_if_online and webhook.status != TriggerStatus.ONLINE:
        return
    if webhook.awaitable is not False or webhook.trigger_id is None:
        return
    target_types = await session.scalars(
        select(TriggerBinding.target_type)
        .where(
            TriggerBinding.workspace_id == webhook.workspace_id,
            TriggerBinding.trigger_id == webhook.trigger_id,
            TriggerBinding.status == TriggerStatus.ONLINE.value,
            or_(
                TriggerBinding.workflow_id.is_(None),
                TriggerBinding.workflow_id != webhook.workflow_id,
            ),
        )
        .distinct()
    )
    for target_type in target_types:
        if (scope := execute_scope_for(target_type)) is not None:
            check_scopes(role, scope)


async def lock_trigger_webhook(
    session: AsyncSession, workspace_id: uuid.UUID, trigger_id: uuid.UUID
) -> Webhook | None:
    """Lock the webhook behind a trigger until commit, read fresh.

    Taken by ``TriggersService`` before it adds a target to a webhook, so a
    concurrent wait mode change waits for it (see ``_check_wait_mode_change``).
    """
    return await session.scalar(
        select(Webhook)
        .where(Webhook.workspace_id == workspace_id, Webhook.trigger_id == trigger_id)
        .with_for_update(of=Webhook)
        .execution_options(populate_existing=True)
    )


async def _write_webhook(
    session: AsyncSession,
    locked: _LockedWebhook,
    params: WebhookUpdate,
    *,
    role: Role | None = None,
    trigger_name: str | None = None,
    as_trigger: bool = False,
) -> None:
    """Apply ``params`` and keep the webhook's trigger row in step.

    A webhook that is online after the update (or ``as_trigger``, a create
    from the Triggers tab) gets a trigger row if it has none. One that has a
    row gets its status, name and timestamp written with it. A wait mode
    change (``WebhookTriggerUpdate.awaitable``) is checked first, with
    ``role``'s plan.
    """
    webhook = locked.webhook
    goes_online = (
        params.status == TriggerStatus.ONLINE and webhook.status != TriggerStatus.ONLINE
    )
    # As the Triggers tab: changing which requests an online webhook takes
    # (methods, allowlist, ...) is a change to what its targets run on.
    changes_online = webhook.status == TriggerStatus.ONLINE and bool(
        params.model_fields_set - {"status"}
    )
    if role is not None and (goes_online or changes_online):
        # The caller holds the webhook row lock (``lock_webhook``).
        await authorize_webhook_reach(session, role, webhook, lock=False)
    if isinstance(params, WebhookTriggerUpdate) and params.awaitable is not None:
        if role is None:
            raise TracecatAuthorizationError("A wait mode change needs a role")
        await _check_wait_mode_change(session, role, webhook, params.awaitable)
    for key, value in params.model_dump(exclude_unset=True).items():
        # Safety: params have been validated by WebhookUpdate.
        setattr(webhook, key, value)
    session.add(webhook)
    if webhook.trigger_id is None:
        if as_trigger or webhook.status == TriggerStatus.ONLINE:
            await add_webhook_trigger(
                session,
                webhook,
                name=trigger_name or default_trigger_name(locked.workflow_title),
            )
        return
    # The header's timestamp covers its settings too. The database trigger
    # also copies the status; writing it here keeps the loaded row current.
    values: dict[str, Any] = {"updated_at": func.now()}
    if "status" in params.model_fields_set:
        values["status"] = webhook.status
    if trigger_name is not None:
        values["name"] = trigger_name
    await session.execute(
        update(Trigger)
        .where(
            Trigger.workspace_id == webhook.workspace_id,
            Trigger.id == webhook.trigger_id,
        )
        .values(**values)
    )


async def _guard_write(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    workflow_id: WorkflowID,
    params: WebhookUpdate,
) -> None:
    # Customers may toggle a managed workflow's webhook on and off; its other
    # settings come from the package. A toggle still takes the ownership lock,
    # so it cannot land while a rollout carries the old status forward. Wait
    # mode counts as a setting: turning it off lets the package's webhook URL
    # start other targets, so a managed workflow's webhook keeps it on.
    if params.model_fields_set - {"status"}:
        await ensure_unmanaged(
            session,
            workspace_id=workspace_id,
            resource_type=SyncResourceType.WORKFLOW,
            local_id=WorkflowUUID.new(workflow_id),
        )
    else:
        await hold_for_customer_write(session, workspace_id)


@require_scope("workflow:update")
@audit_log(
    resource_type="webhook",
    action="create",
    resource_id_attr="id",
)
async def create_webhook(
    *,
    role: Role,
    session: AsyncSession,
    workflow_id: WorkflowID,
    params: WebhookCreate,
) -> Webhook:
    """Create a webhook for a workflow."""
    if role.workspace_id is None:
        raise TracecatAuthorizationError("Webhook creation requires a workspace")
    # Locking the workflow serializes concurrent creates for the existence check.
    # The title column is NOT NULL, so None means no such workflow.
    title = await session.scalar(
        select(Workflow.title)
        .where(Workflow.workspace_id == role.workspace_id, Workflow.id == workflow_id)
        .with_for_update()
    )
    if title is None:
        raise TracecatNotFoundError("Workflow not found")
    if await get_webhook(session, role.workspace_id, workflow_id) is not None:
        raise TracecatConflictError(
            "Workflow already has a webhook. Update it with PATCH instead."
        )
    webhook = Webhook(
        workspace_id=role.workspace_id,
        methods=cast(list[str], params.methods),
        workflow_id=workflow_id,
        status=params.status,
        allowlisted_cidrs=params.allowlisted_cidrs,
        include_headers=params.include_headers,
    )
    session.add(webhook)
    if webhook.status == TriggerStatus.ONLINE:
        await add_webhook_trigger(session, webhook, name=default_trigger_name(title))
    await session.commit()
    await session.refresh(webhook)
    return webhook


@require_scope("workflow:update")
@audit_log(
    resource_type="webhook",
    action="update",
    resource_id_attr="id",
    attempt_metadata=_webhook_update_audit_details,
)
async def update_webhook(
    *,
    role: Role,
    session: AsyncSession,
    workflow_id: WorkflowID,
    params: WebhookUpdate,
) -> Webhook:
    """Update webhook configuration shared by all control-plane callers.

    Turning the webhook on gives it its trigger row if it has none.
    """
    if role.workspace_id is None:
        raise TracecatAuthorizationError("Webhook update requires a workspace")
    await _guard_write(session, role.workspace_id, workflow_id, params)
    title, webhook = await lock_webhook(
        session, role.workspace_id, WorkflowUUID.new(workflow_id)
    )
    if title is None or webhook is None:
        raise TracecatNotFoundError("Webhook not found")
    await _write_webhook(session, _LockedWebhook(title, webhook), params, role=role)
    await session.commit()
    await session.refresh(webhook)
    return webhook


# ----- Entry points for the Triggers tab -----
# Each writes the webhook and its trigger row and binding, and commits, so its
# ``webhook`` audit record follows the commit as on the workflow page. Each
# needs ``workflow:update``, as the workflow page's webhook panel does: the
# Triggers tab is another way in, not a way around it.


async def _trigger_webhook_workflow(
    session: AsyncSession, workspace_id: uuid.UUID, trigger_id: uuid.UUID
) -> WorkflowUUID:
    """The workflow of the webhook behind a trigger.

    Raises:
        TracecatNotFoundError: If no webhook belongs to the trigger.
    """
    workflow_id = await session.scalar(
        select(Webhook.workflow_id).where(
            Webhook.workspace_id == workspace_id, Webhook.trigger_id == trigger_id
        )
    )
    if workflow_id is None:
        raise TracecatNotFoundError(f"No webhook for trigger {trigger_id}")
    return WorkflowUUID.new(workflow_id)


async def _lock_trigger_webhook(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    workflow_id: uuid.UUID,
    trigger_id: uuid.UUID,
) -> _LockedWebhook:
    title, webhook = await lock_webhook(session, workspace_id, workflow_id)
    # Read again under the lock: the trigger may have been deleted meanwhile.
    if title is None or webhook is None or webhook.trigger_id != trigger_id:
        raise TracecatNotFoundError(f"No webhook for trigger {trigger_id}")
    return _LockedWebhook(title, webhook)


def _changed(webhook: Webhook, params: WebhookUpdate) -> WebhookUpdate:
    """Only the fields of ``params`` that differ from the webhook's.

    A Triggers tab config carries every setting; keeping only the changes
    lets a managed workflow's webhook be turned on and off from the tab, as
    on the workflow page, while its other settings stay the package's.
    """
    current = {
        "status": webhook.status,
        "methods": sorted(webhook.methods or []),
        "allowlisted_cidrs": webhook.allowlisted_cidrs or [],
        "include_headers": bool(webhook.include_headers),
        "awaitable": webhook.awaitable,
    }
    changed: dict[str, Any] = {}
    for key, value in params.model_dump(exclude_unset=True).items():
        compared = sorted(value) if key == "methods" else value
        if compared != current.get(key):
            changed[key] = value
    return type(params).model_validate(changed)


def _changed_fields(
    params: WebhookUpdate, trigger_name: str | None
) -> AuditEventDetails:
    changed = set(params.model_fields_set)
    if trigger_name is not None:
        changed.add("name")
    return AuditEventDetails(data={"changed_fields": sorted(changed)})


def _create_trigger_audit_details(
    *,
    role: Role,
    session: AsyncSession,
    workflow_id: WorkflowID,
    params: WebhookUpdate,
    trigger_name: str,
) -> AuditEventDetails:
    return _changed_fields(params, trigger_name)


def _update_trigger_audit_details(
    *,
    role: Role,
    session: AsyncSession,
    trigger_id: uuid.UUID,
    params: WebhookUpdate,
    trigger_name: str | None = None,
) -> AuditEventDetails:
    return _changed_fields(params, trigger_name)


@require_scope("workflow:update")
@audit_log(
    resource_type="webhook",
    action="update",
    resource_id_attr="id",
    attempt_metadata=_create_trigger_audit_details,
)
async def create_trigger_webhook(
    *,
    role: Role,
    session: AsyncSession,
    workflow_id: WorkflowID,
    params: WebhookUpdate,
    trigger_name: str,
) -> Webhook:
    """Make a workflow's webhook a trigger, with the given settings and status.

    The webhook row already exists (every workflow has one); this applies
    ``params`` to it and adds its trigger row and binding.

    Raises:
        TracecatNotFoundError: If the workflow or its webhook is not in the
            workspace.
        TracecatConflictError: If the webhook already is a trigger.
    """
    if role.workspace_id is None:
        raise TracecatAuthorizationError("Webhook update requires a workspace")
    workflow_uuid = WorkflowUUID.new(workflow_id)
    # Ownership lock first, so the row compared below is the one written:
    # no rollout can change it between the managed check and the write.
    await hold_for_customer_write(session, role.workspace_id)
    title, webhook = await lock_webhook(session, role.workspace_id, workflow_uuid)
    if title is None or webhook is None:
        raise TracecatNotFoundError("Webhook not found")
    if webhook.trigger_id is not None:
        raise TracecatConflictError(
            "This workflow's webhook is already a trigger. Open it in the"
            " Triggers tab to change it."
        )
    changes = _changed(webhook, params)
    await _guard_write(session, role.workspace_id, workflow_uuid, changes)
    await _write_webhook(
        session,
        _LockedWebhook(title, webhook),
        changes,
        role=role,
        trigger_name=trigger_name,
        as_trigger=True,
    )
    await session.commit()
    await session.refresh(webhook)
    return webhook


@require_scope("workflow:update")
@audit_log(
    resource_type="webhook",
    action="update",
    resource_id_attr="id",
    attempt_metadata=_update_trigger_audit_details,
)
async def update_trigger_webhook(
    *,
    role: Role,
    session: AsyncSession,
    trigger_id: uuid.UUID,
    params: WebhookUpdate,
    trigger_name: str | None = None,
) -> Webhook:
    """Update the webhook behind a ``webhook`` trigger, and its trigger row.

    Raises:
        TracecatNotFoundError: If no webhook belongs to the trigger.
    """
    if role.workspace_id is None:
        raise TracecatAuthorizationError("Webhook update requires a workspace")
    workflow_id = await _trigger_webhook_workflow(
        session, role.workspace_id, trigger_id
    )
    # Ownership lock first, so the row compared below is the one written:
    # no rollout can change it between the managed check and the write.
    await hold_for_customer_write(session, role.workspace_id)
    locked = await _lock_trigger_webhook(
        session, role.workspace_id, workflow_id, trigger_id
    )
    changes = _changed(locked.webhook, params)
    await _guard_write(session, role.workspace_id, workflow_id, changes)
    await _write_webhook(session, locked, changes, role=role, trigger_name=trigger_name)
    await session.commit()
    await session.refresh(locked.webhook)
    return locked.webhook


@require_scope("workflow:update")
@audit_log(resource_type="webhook", action="update", resource_id_attr="id")
async def delete_trigger_webhook(
    *, role: Role, session: AsyncSession, trigger_id: uuid.UUID
) -> Webhook:
    """Turn the webhook behind a trigger offline and delete the trigger row.

    The webhook row stays (every workflow has one), with its settings and
    URL; it gets a new trigger row when it is next turned on.

    Raises:
        TracecatNotFoundError: If no webhook belongs to the trigger.
    """
    if role.workspace_id is None:
        raise TracecatAuthorizationError("Webhook update requires a workspace")
    workflow_id = await _trigger_webhook_workflow(
        session, role.workspace_id, trigger_id
    )
    # Only the status changes, as for an on/off toggle on the workflow page.
    await hold_for_customer_write(session, role.workspace_id)
    locked = await _lock_trigger_webhook(
        session, role.workspace_id, workflow_id, trigger_id
    )
    locked.webhook.status = TriggerStatus.OFFLINE.value
    session.add(locked.webhook)
    await session.flush()
    # The key nulls webhook.trigger_id; the binding goes by cascade.
    await session.execute(
        delete(Trigger).where(
            Trigger.workspace_id == role.workspace_id, Trigger.id == trigger_id
        )
    )
    await session.commit()
    await session.refresh(locked.webhook)
    return locked.webhook
