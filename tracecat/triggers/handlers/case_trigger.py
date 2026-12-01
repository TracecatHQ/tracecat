"""Handler for ``case_trigger`` triggers."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select

from tracecat.cases.triggers.types import AGENT_CASE_EVENT_NOTICE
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
from tracecat.workflow.case_triggers.schemas import (
    CaseTriggerConfig,
    CaseTriggerUpdate,
)
from tracecat.workflow.case_triggers.service import CaseTriggersService
from tracecat.workflow.executions.enums import TriggerType


class CaseTriggerHandler(BaseTriggerHandler):
    """Trigger handler for ``case_trigger`` triggers."""

    kind: TriggerKind = TriggerKind.CASE_TRIGGER
    entitlement: Entitlement | None = Entitlement.CASE_ADDONS
    read_scope: str | None = "workflow:read"
    # A target gets the case's content with each event.
    receive_scope: str | None = "case:read"
    source_kinds: frozenset[EventSourceKind] = frozenset()
    # Targets are managed through bindings: adding one needs
    # ``trigger_targets`` (``TriggersService._targets_changed``).
    fixed_target_message: str | None = None
    trigger_type: TriggerType = TriggerType.CASE
    agent_event_notice: str | None = AGENT_CASE_EVENT_NOTICE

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
        and binding, or make a case trigger with no workflow of its own.

        The case trigger service writes all three. Changing a workflow's case
        trigger needs ``workflow:update``, as on the workflow page; the
        binding makes every matching case event run the workflow, so it also
        needs ``workflow:execute``. A case trigger with no workflow of its own
        starts nothing until targets are bound to it, and needs
        ``trigger_targets``.
        """
        config = params.config
        if not isinstance(config, CaseEventTriggerConfig):
            raise TypeError(f"Expected CaseEventTriggerConfig, got {type(config)}")
        if config.workflow_id is None:
            return await self._create_standalone(ctx, params, config)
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
        workflow_id = await self.own_workflow_id(ctx, trigger)
        if isinstance(params.config, CaseEventTriggerConfig):
            if "workflow_id" in params.config.model_fields_set and (
                _workflow_uuid(params.config.workflow_id) != workflow_id
            ):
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
        case_triggers = CaseTriggersService(ctx.session, ctx.role)
        try:
            if workflow_id is None:
                await case_triggers.update_standalone_case_trigger(
                    trigger.id, update, trigger_name=params.name
                )
            else:
                await case_triggers.update_trigger_case_trigger(
                    trigger.id, update, trigger_name=params.name
                )
        except TracecatNotFoundError as e:
            raise TriggerError(TriggerErrorCode.NOT_FOUND, str(e)) from e
        except TracecatValidationError as e:
            raise TriggerError(TriggerErrorCode.INVALID, str(e)) from e
        return trigger

    async def delete(self, ctx: HandlerContext, trigger: Trigger) -> None:
        """Turn a workflow's case trigger offline and delete the trigger row;
        the case trigger stays. A case trigger with no workflow of its own is
        deleted with its trigger row."""
        case_triggers = CaseTriggersService(ctx.session, ctx.role)
        try:
            # Both commit.
            if await self.own_workflow_id(ctx, trigger) is None:
                await case_triggers.delete_standalone_case_trigger(trigger.id)
            else:
                # Turns the case trigger offline and deletes the trigger row;
                # the case trigger stays.
                await case_triggers.delete_trigger_case_trigger(trigger.id)
        except TriggerError:
            await ctx.session.rollback()
            raise
        except TracecatNotFoundError as e:
            await ctx.session.rollback()
            raise not_found("Trigger") from e
        except BaseException:
            await ctx.session.rollback()
            raise

    async def _create_standalone(
        self,
        ctx: HandlerContext,
        params: TriggerCreate,
        config: CaseEventTriggerConfig,
    ) -> Trigger:
        """Make a case trigger with no workflow of its own, and its trigger row."""
        try:
            settings = CaseTriggerConfig(
                status=params.status.value,
                event_types=config.event_types,
                tag_filters=config.tag_filters,
            )
        except ValidationError as e:
            raise TriggerError(
                TriggerErrorCode.INVALID,
                "A case trigger needs at least one case event to be online",
            ) from e
        try:
            case_trigger = await CaseTriggersService(
                ctx.session, ctx.role
            ).create_standalone_case_trigger(settings, trigger_name=params.name)
        except TracecatNotFoundError as e:
            await ctx.session.rollback()
            raise TriggerError(TriggerErrorCode.NOT_FOUND, str(e)) from e
        except BaseException:
            await ctx.session.rollback()
            raise
        if case_trigger.trigger_id is None:
            raise RuntimeError(
                f"Case trigger {case_trigger.id} was saved without a trigger"
            )
        return await get_trigger_row(ctx, case_trigger.trigger_id)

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


def _workflow_uuid(workflow_id: uuid.UUID | str | None) -> WorkflowUUID | None:
    return WorkflowUUID.new(workflow_id) if workflow_id is not None else None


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
            "workflow_id": _workflow_uuid(case_trigger.workflow_id),
            "case_trigger_id": case_trigger.id,
            "event_types": list(case_trigger.event_types or []),
            "tag_filters": list(case_trigger.tag_filters or []),
        }
    )
