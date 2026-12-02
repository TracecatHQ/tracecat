"""Write case trigger outbox rows in the case transaction."""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import ColumnElement, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config
from tracecat.cases.enums import CaseEventType
from tracecat.cases.triggers.types import CaseCommentWorkflowTrigger
from tracecat.db.models import CaseEvent, CaseTrigger, CaseTriggerOutbox, Trigger
from tracecat.triggers.chain_context import current_trigger_chain
from tracecat.triggers.enums import TriggerKind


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


async def case_trigger_chain(
    session: AsyncSession, workspace_id: uuid.UUID
) -> tuple[uuid.UUID, ...]:
    """The trigger chain of the change, if a run or agent that a case trigger
    started made it; otherwise empty.

    Case triggers give each workflow run and agent session they start a
    trigger chain that holds the case trigger. Their case changes do not fire
    case triggers, so a run or agent that updates a case cannot trigger
    itself, or other targets, in a loop. The ``wf_exec_id`` check
    (``is_workflow_originated``) does not catch these changes: an action's or
    an agent tool's case write reaches the API without a run context.

    Reads only when the change has a chain: an agent's tool call costs one
    primary key read for its session's chain, and a chain costs one more
    read to check for a case trigger (matching either a ``case_trigger``
    ``Trigger`` row or a ``CaseTrigger`` row in the workspace, regardless of
    status).
    """
    chain = await current_trigger_chain(session, workspace_id)
    if not chain:
        return ()
    has_case_trigger = await session.scalar(
        select(
            or_(
                exists().where(
                    Trigger.workspace_id == workspace_id,
                    Trigger.id.in_(chain),
                    Trigger.kind == TriggerKind.CASE_TRIGGER.value,
                ),
                exists().where(
                    CaseTrigger.workspace_id == workspace_id,
                    CaseTrigger.id.in_(chain),
                ),
            )
        )
    )
    return chain if has_case_trigger else ()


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
    workspace has an online trigger for its event type. Disabling case
    triggers stops both, as the Redis publisher did.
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
        if await case_trigger_chain(session, event.workspace_id):
            return
    elif chain := await case_trigger_chain(session, event.workspace_id):
        # The picked workflow still runs, carrying the chain on so its own
        # case changes fire nothing; the comment fires no case triggers.
        comment_workflow = comment_workflow.model_copy(
            update={"trigger_chain": list(chain)}
        )

    session.add(
        CaseTriggerOutbox(
            workspace_id=event.workspace_id,
            case_id=event.case_id,
            event_id=event.id,
            extras=comment_workflow.model_dump(mode="json")
            if comment_workflow is not None
            else None,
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
    originated: dict[uuid.UUID, bool] = {}
    for event in events:
        if is_workflow_originated(event):
            continue
        key = (event.workspace_id, CaseEventType(event.type))
        if key not in online:
            online[key] = await has_online_trigger(session, *key)
        if not online[key]:
            continue
        if event.workspace_id not in originated:
            originated[event.workspace_id] = bool(
                await case_trigger_chain(session, event.workspace_id)
            )
        if not originated[event.workspace_id]:
            session.add(
                CaseTriggerOutbox(
                    workspace_id=event.workspace_id,
                    case_id=event.case_id,
                    event_id=event.id,
                    extras=None,
                )
            )
