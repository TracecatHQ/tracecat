"""Write case trigger outbox rows in the case transaction."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import ColumnElement, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config
from tracecat.cases.enums import CaseEventType
from tracecat.cases.triggers.types import (
    CaseCommentWorkflowTrigger,
    CaseTriggerOutboxExtras,
)
from tracecat.db.models import CaseEvent, CaseTrigger, CaseTriggerOutbox
from tracecat.logger import logger
from tracecat.triggers.chain import TRIGGER_CHAIN_MAX_LENGTH
from tracecat.triggers.chain_context import current_trigger_chain

CASE_TRIGGER_SKIPPED_EVENT = "case_trigger.skipped"
"""Log event for a case trigger event or trigger skipped by the chain guard."""


def matching_trigger_event_types(event_type: CaseEventType) -> tuple[str, ...]:
    """Return the trigger subscriptions that an event type fires.

    Cases emit ``case_closed`` / ``case_reopened`` instead of
    ``status_changed`` for those transitions, so triggers subscribed to
    ``status_changed`` must match them too.
    """
    if event_type in (CaseEventType.CASE_CLOSED, CaseEventType.CASE_REOPENED):
        return (event_type.value, CaseEventType.STATUS_CHANGED.value)
    return (event_type.value,)


def online_trigger_filter(
    workspace_id: uuid.UUID, event_type: CaseEventType
) -> ColumnElement[bool]:
    """Filter online case triggers in a workspace that an event type fires."""
    return (
        (CaseTrigger.workspace_id == workspace_id)
        & (CaseTrigger.status == "online")
        & or_(
            *[
                CaseTrigger.event_types.contains([matching_type])
                for matching_type in matching_trigger_event_types(event_type)
            ]
        )
    )


def is_workflow_originated(event: CaseEvent) -> bool:
    """Whether a workflow run made this case change.

    Case triggers do not fire on these events, so a workflow that updates a
    case cannot trigger itself in a loop.
    """
    return isinstance(event.data, dict) and bool(event.data.get("wf_exec_id"))


def _chain_extras(chain: Sequence[uuid.UUID]) -> dict[str, Any] | None:
    """Serialize a non-empty trigger chain for ``case_trigger_outbox.extras``."""
    if not chain:
        return None
    return CaseTriggerOutboxExtras(trigger_chain=list(chain)).model_dump(mode="json")


async def has_online_trigger(
    session: AsyncSession, workspace_id: uuid.UUID, event_type: CaseEventType
) -> bool:
    """Whether the workspace has an online trigger that the event type fires."""
    return bool(
        await session.scalar(
            select(exists().where(online_trigger_filter(workspace_id, event_type)))
        )
    )


async def enqueue_case_trigger(
    session: AsyncSession,
    *,
    event: CaseEvent,
    comment_workflow: CaseCommentWorkflowTrigger | None = None,
) -> None:
    """Add an outbox row for a case event when it may start a workflow.

    The row commits or rolls back with the case change. A comment that picks a
    workflow always gets a row; any other event gets one only when the
    workspace has an online trigger for its event type and the writer's trigger
    chain is below ``TRIGGER_CHAIN_MAX_LENGTH``. The writer's chain travels on
    the row so the dispatcher skips triggers already in it and extends the
    chain on each started run. Disabling case triggers stops both, as the Redis
    publisher did.
    """
    if not config.TRACECAT__CASE_TRIGGERS_ENABLED:
        return
    if comment_workflow is None:
        if is_workflow_originated(event):
            return
        if not await has_online_trigger(
            session, event.workspace_id, CaseEventType(event.type)
        ):
            return
        chain = await current_trigger_chain(session, event.workspace_id)
        if len(chain) >= TRIGGER_CHAIN_MAX_LENGTH:
            logger.info(
                CASE_TRIGGER_SKIPPED_EVENT,
                reason="chain_limit",
                event_id=str(event.id),
                case_id=str(event.case_id),
                workspace_id=str(event.workspace_id),
                chain=[str(each) for each in chain],
            )
            return
        extras = _chain_extras(chain)
    else:
        chain = await current_trigger_chain(session, event.workspace_id)
        if chain:
            # The picked workflow still runs, carrying the chain on; configured
            # case triggers apply the chain rule (no re-entry, depth cap) at
            # dispatch.
            comment_workflow = comment_workflow.model_copy(
                update={"trigger_chain": list(chain[:TRIGGER_CHAIN_MAX_LENGTH])}
            )
        extras = comment_workflow.model_dump(mode="json")

    session.add(
        CaseTriggerOutbox(
            workspace_id=event.workspace_id,
            case_id=event.case_id,
            event_id=event.id,
            extras=extras,
        )
    )


async def enqueue_case_triggers(
    session: AsyncSession, *, events: Sequence[CaseEvent]
) -> None:
    """Add outbox rows for many case events, checking each event type once."""
    if not config.TRACECAT__CASE_TRIGGERS_ENABLED:
        return
    online: dict[tuple[uuid.UUID, CaseEventType], bool] = {}
    # The events come from one change, so one writer: checked once a
    # workspace, and only once an event would add a row.
    chains: dict[uuid.UUID, tuple[uuid.UUID, ...]] = {}
    for event in events:
        if is_workflow_originated(event):
            continue
        key = (event.workspace_id, CaseEventType(event.type))
        if key not in online:
            online[key] = await has_online_trigger(session, *key)
        if not online[key]:
            continue
        if event.workspace_id not in chains:
            chain = await current_trigger_chain(session, event.workspace_id)
            chains[event.workspace_id] = chain
            if len(chain) >= TRIGGER_CHAIN_MAX_LENGTH:
                logger.info(
                    CASE_TRIGGER_SKIPPED_EVENT,
                    reason="chain_limit",
                    event_id=str(event.id),
                    case_id=str(event.case_id),
                    workspace_id=str(event.workspace_id),
                    chain=[str(each) for each in chain],
                )
        chain = chains[event.workspace_id]
        if len(chain) >= TRIGGER_CHAIN_MAX_LENGTH:
            continue
        session.add(
            CaseTriggerOutbox(
                workspace_id=event.workspace_id,
                case_id=event.case_id,
                event_id=event.id,
                extras=_chain_extras(chain),
            )
        )
