"""Handler for ``case_trigger`` triggers."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import select

from tracecat.db.models import CaseTrigger, Trigger
from tracecat.exceptions import (
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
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
    CaseEventTriggerConfig,
    CaseEventTriggerConfigRead,
    TriggerConfigRead,
    TriggerCreate,
    TriggerUpdate,
)
from tracecat.workflow.case_triggers.schemas import CaseTriggerUpdate
from tracecat.workflow.case_triggers.service import CaseTriggersService
from tracecat.workflow.executions.enums import TriggerType

_CASE_TRIGGER_TARGET_FIXED = (
    "A case trigger runs its own workflow only, so its target cannot be"
    " added, changed or removed. Use the case trigger of the other workflow"
    " instead."
)


class CaseTriggerHandler(BaseTriggerHandler):
    """Trigger handler for ``case_trigger`` triggers."""

    kind: TriggerKind = TriggerKind.CASE_TRIGGER
    entitlement: Entitlement | None = Entitlement.CASE_ADDONS
    read_scope: str | None = "workflow:read"
    source_kinds: frozenset[EventSourceKind] = frozenset()
    fixed_target_message: str | None = _CASE_TRIGGER_TARGET_FIXED
    trigger_type: TriggerType = TriggerType.CASE
    agent_event_notice: str | None = None

    async def read_configs(
        self, ctx: HandlerContext, trigger_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, TriggerConfigRead]:
        """Hydrate ``case_trigger`` trigger configs from ``case_trigger`` rows."""
        case_triggers = await ctx.session.scalars(
            select(CaseTrigger).where(
                CaseTrigger.workspace_id == ctx.workspace_id,
                CaseTrigger.trigger_id.in_(trigger_ids),
            )
        )
        return {
            case_trigger.trigger_id: _case_trigger_config(case_trigger)
            for case_trigger in case_triggers
            if case_trigger.trigger_id is not None
        }

    async def create(self, ctx: HandlerContext, params: TriggerCreate) -> Trigger:
        """Make the workflow's case trigger a trigger, with its trigger row
        and binding.

        The case trigger service writes all three. Changing a case trigger
        needs ``workflow:update``, as on the workflow page; the binding makes
        every matching case event run the workflow, so it also needs
        ``workflow:execute``.
        """
        config = params.config
        if not isinstance(config, CaseEventTriggerConfig):
            raise TypeError(f"Expected CaseEventTriggerConfig, got {type(config)}")
        check_can_run(ctx.role, TriggerTargetType.WORKFLOW)
        case_triggers = CaseTriggersService(ctx.session, ctx.role)
        try:
            case_trigger = await case_triggers.create_trigger_case_trigger(
                WorkflowUUID.new(config.workflow_id),
                # The case trigger already exists and may be live: only a
                # status the caller gave changes it, never the default.
                _case_trigger_update(
                    config,
                    params.status if "status" in params.model_fields_set else None,
                ),
                trigger_name=params.name,
            )
        except TracecatNotFoundError as e:
            await ctx.session.rollback()
            raise TriggerError(TriggerErrorCode.NOT_FOUND, str(e)) from e
        except TracecatConflictError as e:
            await ctx.session.rollback()
            raise TriggerError(TriggerErrorCode.CONFLICT, str(e)) from e
        except TracecatValidationError as e:
            await ctx.session.rollback()
            raise TriggerError(TriggerErrorCode.INVALID, str(e)) from e
        except BaseException:
            await ctx.session.rollback()
            raise
        if case_trigger.trigger_id is None:
            raise RuntimeError(
                f"Case trigger {case_trigger.id} was saved without a trigger"
            )
        return await get_trigger_row(ctx, case_trigger.trigger_id)

    async def update(
        self, ctx: HandlerContext, trigger: Trigger, params: TriggerUpdate
    ) -> Trigger:
        """Send a trigger update to its case trigger, which commits it.

        The case trigger service locks the workflow before it writes the
        trigger row, and commits. A config sets the case trigger settings it
        names; its workflow must stay the case trigger's.
        """
        status = params.status
        if isinstance(params.config, CaseEventTriggerConfig):
            workflow_id = await ctx.session.scalar(
                select(CaseTrigger.workflow_id).where(
                    CaseTrigger.workspace_id == ctx.workspace_id,
                    CaseTrigger.trigger_id == trigger.id,
                )
            )
            if workflow_id != WorkflowUUID.new(params.config.workflow_id):
                raise TriggerError(
                    TriggerErrorCode.INVALID,
                    "A case trigger's workflow cannot change. Use the other"
                    " workflow's case trigger instead.",
                )
            update = _case_trigger_update(params.config, status)
        else:
            update = CaseTriggerUpdate.model_validate(
                {"status": status.value} if status is not None else {}
            )
        try:
            await CaseTriggersService(
                ctx.session, ctx.role
            ).update_trigger_case_trigger(trigger.id, update, trigger_name=params.name)
        except TracecatNotFoundError as e:
            raise TriggerError(TriggerErrorCode.NOT_FOUND, str(e)) from e
        except TracecatValidationError as e:
            raise TriggerError(TriggerErrorCode.INVALID, str(e)) from e
        return trigger

    async def delete(self, ctx: HandlerContext, trigger: Trigger) -> None:
        """Turn the case trigger offline and delete the trigger row; it stays."""
        try:
            # Commits. Turns the case trigger offline and deletes the trigger
            # row; the case trigger stays.
            await CaseTriggersService(
                ctx.session, ctx.role
            ).delete_trigger_case_trigger(trigger.id)
        except TracecatNotFoundError as e:
            await ctx.session.rollback()
            raise not_found("Trigger") from e
        except BaseException:
            await ctx.session.rollback()
            raise

    async def own_workflow_id(
        self, ctx: HandlerContext, trigger: Trigger
    ) -> uuid.UUID | None:
        """Return the case trigger's workflow ID, failing closed if missing."""
        row = (
            await ctx.session.execute(
                select(CaseTrigger.workflow_id).where(
                    CaseTrigger.workspace_id == ctx.workspace_id,
                    CaseTrigger.trigger_id == trigger.id,
                )
            )
        ).one_or_none()
        if row is None:
            raise not_found("Trigger settings")
        return row[0]


def _case_trigger_update(
    config: CaseEventTriggerConfig, status: TriggerStatus | None
) -> CaseTriggerUpdate:
    """A case trigger config as a case trigger update: the settings the
    caller gave, and the status when one is given.

    Settings left out keep the case trigger's saved values.
    """
    values: dict[str, Any] = config.model_dump(
        exclude={"kind", "workflow_id"}, exclude_unset=True
    )
    if status is not None:
        values["status"] = status.value
    return CaseTriggerUpdate.model_validate(values)


def _case_trigger_config(case_trigger: CaseTrigger) -> CaseEventTriggerConfigRead:
    """The trigger view of a case trigger row.

    Only callers with ``workflow:read`` and ``case_addons`` get here
    (``read_scope``, ``entitlement``), the same callers
    ``GET /workflows/{id}/case-trigger`` answers.
    """
    return CaseEventTriggerConfigRead.model_validate(
        {
            "kind": TriggerKind.CASE_TRIGGER,
            "workflow_id": WorkflowUUID.new(case_trigger.workflow_id),
            "case_trigger_id": case_trigger.id,
            "event_types": list(case_trigger.event_types or []),
            "tag_filters": list(case_trigger.tag_filters or []),
        }
    )
