"""Handler for ``webhook`` triggers."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import select

from tracecat.db.models import Trigger, Webhook
from tracecat.exceptions import TracecatConflictError, TracecatNotFoundError
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.enums import (
    EventSourceKind,
    TriggerErrorCode,
    TriggerKind,
    TriggerStatus,
    TriggerTargetType,
)
from tracecat.triggers.exceptions import TriggerError
from tracecat.triggers.handlers.base import (
    BaseTriggerHandler,
    HandlerContext,
    check_can_run,
    get_trigger_row,
    not_found,
)
from tracecat.triggers.schemas import (
    TriggerConfigRead,
    TriggerCreate,
    TriggerUpdate,
    WebhookTriggerConfig,
    WebhookTriggerConfigRead,
)
from tracecat.webhooks import service as webhook_service
from tracecat.webhooks.schemas import WebhookApiKeyRead, WebhookUpdate
from tracecat.workflow.executions.enums import TriggerType

_WEBHOOK_TARGET_FIXED = (
    "A webhook trigger runs its own workflow only, so its target cannot be"
    " added, changed or removed. Use the webhook of the other workflow"
    " instead."
)


class WebhookTriggerHandler(BaseTriggerHandler):
    """Trigger handler for ``webhook`` triggers."""

    kind: TriggerKind = TriggerKind.WEBHOOK
    entitlement: Entitlement | None = None
    # A webhook's URL holds its secret, and ``workflow:read`` is what shows it
    # on the workflow page.
    read_scope: str | None = "workflow:read"
    source_kinds: frozenset[EventSourceKind] = frozenset()
    fixed_target_message: str | None = _WEBHOOK_TARGET_FIXED
    trigger_type: TriggerType = TriggerType.WEBHOOK
    agent_event_notice: str | None = None

    async def read_configs(
        self, ctx: HandlerContext, trigger_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, TriggerConfigRead]:
        """Hydrate ``webhook`` trigger configs from ``webhook`` rows."""
        # The API key loads with the webhook (one more query).
        webhooks = await ctx.session.scalars(
            select(Webhook).where(
                Webhook.workspace_id == ctx.workspace_id,
                Webhook.trigger_id.in_(trigger_ids),
            )
        )
        return {
            webhook.trigger_id: _webhook_config(webhook)
            for webhook in webhooks
            if webhook.trigger_id is not None
        }

    async def create(self, ctx: HandlerContext, params: TriggerCreate) -> Trigger:
        """Make the workflow's webhook a trigger, with its trigger row and binding.

        The webhook service writes all three. Changing a webhook needs
        ``workflow:update``, as on the workflow page; the binding makes every
        request run the workflow, so it also needs ``workflow:execute``.
        """
        config = params.config
        if not isinstance(config, WebhookTriggerConfig):
            raise TypeError(f"Expected WebhookTriggerConfig, got {type(config)}")
        check_can_run(ctx.role, TriggerTargetType.WORKFLOW)
        try:
            webhook = await webhook_service.create_trigger_webhook(
                role=ctx.role,
                session=ctx.session,
                workflow_id=WorkflowUUID.new(config.workflow_id),
                # The webhook already exists and may be live: only a status
                # the caller gave changes it, never the default.
                params=_webhook_update(
                    config,
                    params.status if "status" in params.model_fields_set else None,
                ),
                trigger_name=params.name,
            )
        except TracecatNotFoundError as e:
            await ctx.session.rollback()
            raise not_found("Workflow") from e
        except TracecatConflictError as e:
            await ctx.session.rollback()
            raise TriggerError(TriggerErrorCode.CONFLICT, str(e)) from e
        except BaseException:
            await ctx.session.rollback()
            raise
        if webhook.trigger_id is None:
            raise RuntimeError(f"Webhook {webhook.id} was saved without a trigger")
        return await get_trigger_row(ctx, webhook.trigger_id)

    async def update(
        self, ctx: HandlerContext, trigger: Trigger, params: TriggerUpdate
    ) -> Trigger:
        """Send a trigger update to its webhook, which commits it.

        The webhook service locks the workflow and webhook before it writes
        the trigger row, and commits. A config updates the webhook settings it
        names (omitted settings keep their saved values); its workflow must
        stay the webhook's.
        """
        status = params.status
        if isinstance(params.config, WebhookTriggerConfig):
            workflow_id = await ctx.session.scalar(
                select(Webhook.workflow_id).where(
                    Webhook.workspace_id == ctx.workspace_id,
                    Webhook.trigger_id == trigger.id,
                )
            )
            if workflow_id != WorkflowUUID.new(params.config.workflow_id):
                raise TriggerError(
                    TriggerErrorCode.INVALID,
                    "A webhook's workflow cannot change. Use the other"
                    " workflow's webhook instead.",
                )
            update = _webhook_update(params.config, status)
        else:
            update = WebhookUpdate.model_validate(
                {"status": status.value} if status is not None else {}
            )
        try:
            await webhook_service.update_trigger_webhook(
                role=ctx.role,
                session=ctx.session,
                trigger_id=trigger.id,
                params=update,
                trigger_name=params.name,
            )
        except TracecatNotFoundError as e:
            raise not_found("Trigger") from e
        except TracecatConflictError as e:
            raise TriggerError(TriggerErrorCode.CONFLICT, str(e)) from e
        return trigger

    async def delete(self, ctx: HandlerContext, trigger: Trigger) -> None:
        """Turn the webhook offline and delete the trigger row; the webhook stays."""
        try:
            # Commits. Turns the webhook offline and deletes the trigger row;
            # the webhook stays.
            await webhook_service.delete_trigger_webhook(
                role=ctx.role, session=ctx.session, trigger_id=trigger.id
            )
        except TracecatNotFoundError as e:
            await ctx.session.rollback()
            raise not_found("Trigger") from e
        except BaseException:
            await ctx.session.rollback()
            raise

    async def own_workflow_id(
        self, ctx: HandlerContext, trigger: Trigger
    ) -> uuid.UUID | None:
        """Return the webhook's workflow ID, failing closed if the row is missing."""
        row = (
            await ctx.session.execute(
                select(Webhook.workflow_id).where(
                    Webhook.workspace_id == ctx.workspace_id,
                    Webhook.trigger_id == trigger.id,
                )
            )
        ).one_or_none()
        if row is None:
            raise not_found("Trigger settings")
        return row[0]


def _webhook_update(
    config: WebhookTriggerConfig, status: TriggerStatus | None
) -> WebhookUpdate:
    """A webhook trigger config as a webhook update: the settings the caller
    gave, and the status when one is given.

    Settings left out keep the webhook's saved values. Their defaults must not
    be written: an empty ``allowlisted_cidrs`` allows every address.
    """
    values: dict[str, Any] = config.model_dump(
        exclude={"kind", "workflow_id"}, exclude_unset=True
    )
    if status is not None:
        values["status"] = status.value
    return WebhookUpdate.model_validate(values)


def _webhook_config(webhook: Webhook) -> WebhookTriggerConfigRead:
    """The trigger view of a webhook row, URL included.

    Only callers with ``workflow:read`` get here (``read_scope``), the same
    callers ``GET /workflows/{id}/webhook`` shows the URL to.
    """
    api_key = webhook.api_key
    return WebhookTriggerConfigRead(
        kind=TriggerKind.WEBHOOK,
        workflow_id=WorkflowUUID.new(webhook.workflow_id),
        webhook_id=webhook.id,
        methods=list(webhook.methods or []),
        allowlisted_cidrs=list(webhook.allowlisted_cidrs or []),
        include_headers=bool(webhook.include_headers),
        url=webhook.url,
        api_key=(
            WebhookApiKeyRead.model_validate(api_key, from_attributes=True)
            if api_key is not None
            else None
        ),
    )
