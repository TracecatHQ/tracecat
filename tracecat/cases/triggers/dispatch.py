"""Start the workflow runs that case trigger outbox rows are waiting for.

This is the outbox counterpart of the Redis consumer's message handling,
without the Redis lock and done keys. Each run has a fixed execution ID and
starts with ``REJECT_DUPLICATE``, so repeating a row after a crash or retry
starts nothing twice. A row is deleted in the same transaction that records
its outcome, after every start for it has been accepted.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, nullcontext
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

from pydantic import ValidationError
from sqlalchemy import ColumnElement, and_, exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from temporalio.exceptions import WorkflowAlreadyStartedError

from tracecat.agent.session.service import (
    AgentSessionService,
    refuse_channel_envelope,
)
from tracecat.audit.enums import AuditEventStatus
from tracecat.auth.types import Role
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.cases.enums import CaseEventType
from tracecat.cases.event_schemas import ResponseRunEvent, UserMentionedEvent
from tracecat.cases.schemas import CaseCommentWorkflowStatus
from tracecat.cases.triggers.audit import audit_comment_workflow_execution
from tracecat.cases.triggers.outbox import (
    CASE_TRIGGER_SKIPPED_EVENT,
    online_trigger_filter,
)
from tracecat.cases.triggers.types import (
    AGENT_CASE_EVENT_NOTICE,
    CaseCommentWorkflowTrigger,
    CaseTriggerMentionedUser,
    CaseTriggerOutboxExtras,
    CaseTriggerPayload,
    CaseTriggerTag,
    CommentWorkflowPayload,
)
from tracecat.db.engine import get_async_session_bypass_rls_context_manager
from tracecat.db.models import (
    Case,
    CaseComment,
    CaseEvent,
    CaseTrigger,
    CaseTriggerOutbox,
    Trigger,
    TriggerBinding,
    User,
    Workspace,
)
from tracecat.dsl.common import DSLInput
from tracecat.exceptions import (
    TracecatDSLError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.identifiers.workflow import (
    ExecutionUUID,
    WorkflowExecutionID,
    WorkflowUUID,
)
from tracecat.logger import logger
from tracecat.registry.lock.types import RegistryLock
from tracecat.response_actions.case_events import record_response_dispatch
from tracecat.response_actions.service import ResponseActionsService
from tracecat.sanitization import redact_sensitive_text
from tracecat.tiers.access import is_org_entitled
from tracecat.tiers.enums import Entitlement
from tracecat.triggers import start as trigger_start
from tracecat.triggers.chain import TRIGGER_CHAIN_MAX_LENGTH, extend_trigger_chain
from tracecat.triggers.dispatch_types import (
    AgentTarget,
    PublishedWorkflow,
    StartOutcome,
    Target,
    WorkflowTarget,
)
from tracecat.triggers.enums import TriggerStatus, TriggerTargetType
from tracecat.triggers.types import KNOWN_TARGET_TYPES
from tracecat.workflow.executions.enums import TriggerType
from tracecat.workflow.executions.service import WorkflowExecutionsService
from tracecat.workflow.management.definitions import WorkflowDefinitionsService

CASE_TRIGGER_SERVICE_ID = "tracecat-case-triggers"
OUTBOX_BATCH_SIZE = 100
# A row that failed sits out batches this long before its next attempt, so a
# row that keeps failing cannot fail every batch and hold the activity in
# retry backoff while other rows wait.
OUTBOX_RETRY_DELAY = timedelta(seconds=30)
# Errors from bad input that fail every attempt the same way, such as a
# workflow timeout too large to convert. Retrying them would hold the row
# forever, so the start is logged and dropped as the Redis consumer did.
# Temporal, database and storage outages raise other types and are retried.
PERMANENT_START_ERRORS: tuple[type[Exception], ...] = (
    ValueError,
    TypeError,
    ArithmeticError,
)
_TAG_EVENT_TYPES = frozenset({CaseEventType.TAG_ADDED, CaseEventType.TAG_REMOVED})


def case_trigger_exec_id(
    event_id: uuid.UUID, workflow_id: uuid.UUID
) -> WorkflowExecutionID:
    """The fixed execution ID of the run a case event starts for a workflow."""
    exec_uuid = ExecutionUUID.new(uuid.uuid5(event_id, str(workflow_id)))
    return f"{WorkflowUUID.new(workflow_id).short()}/{exec_uuid.short()}"


def _own_workflow_only(trigger: CaseTrigger, targets: Sequence[Target]) -> bool:
    """Whether a trigger with a workflow of its own has no online target but
    that workflow.

    No online target at all counts too: the own workflow's target cannot be
    turned off or removed, so that is a row written outside the service, and
    today's code starts the own workflow regardless.
    """
    if trigger.workflow_id is None:
        return False
    match targets:
        case []:
            return True
        case [WorkflowTarget(workflow_id=workflow_id)]:
            return workflow_id == trigger.workflow_id
        case _:
            return False


def _ready_to_dispatch() -> ColumnElement[bool]:
    """Rows never attempted, or whose last failure is older than the retry delay.

    Both timestamps start as the insert time; a failed attempt touches only
    ``updated_at``.
    """
    return ~and_(
        CaseTriggerOutbox.updated_at > CaseTriggerOutbox.created_at,
        CaseTriggerOutbox.updated_at > func.now() - OUTBOX_RETRY_DELAY,
    )


async def outbox_has_rows() -> bool:
    """Whether any outbox row is ready to be dispatched."""
    async with get_async_session_bypass_rls_context_manager() as session:
        return bool(await session.scalar(select(exists().where(_ready_to_dispatch()))))


async def list_outbox_row_ids(limit: int = OUTBOX_BATCH_SIZE) -> list[int]:
    """The outbox rows to dispatch next, taken from each workspace in turn.

    The batch holds every workspace's least recently attempted row, then every
    workspace's second, and so on, so a burst in one workspace cannot fill the
    batch ahead of the others. A failed row is touched after each attempt and
    sits out batches for ``OUTBOX_RETRY_DELAY``, then rejoins its workspace
    behind the rows that were queued before it failed, so rows that keep
    failing cannot fill every batch.
    """
    dispatch_order = (CaseTriggerOutbox.updated_at, CaseTriggerOutbox.surrogate_id)
    ranked = (
        select(
            CaseTriggerOutbox.surrogate_id,
            CaseTriggerOutbox.updated_at,
            func.row_number()
            .over(partition_by=CaseTriggerOutbox.workspace_id, order_by=dispatch_order)
            .label("workspace_turn"),
        )
        .where(_ready_to_dispatch())
        .subquery()
    )
    async with get_async_session_bypass_rls_context_manager() as session:
        result = await session.scalars(
            select(ranked.c.surrogate_id)
            .order_by(
                ranked.c.workspace_turn,
                ranked.c.updated_at,
                ranked.c.surrogate_id,
            )
            .limit(limit)
        )
        return list(result.all())


async def _touch_outbox_row(row_id: int) -> None:
    async with get_async_session_bypass_rls_context_manager() as session:
        await session.execute(
            update(CaseTriggerOutbox)
            .where(CaseTriggerOutbox.surrogate_id == row_id)
            .values(updated_at=func.clock_timestamp())
        )
        await session.commit()


def _filter_tag_refs(case: Case, event: CaseEvent) -> set[str]:
    """Tag refs that a trigger's tag_filters are matched against.

    Tag events match the added or removed tag; other events match the case's
    current tags.
    """
    if event.type in _TAG_EVENT_TYPES:
        tag_ref = event.data.get("tag_ref") if event.data else None
        return {tag_ref} if tag_ref else set()
    return {tag.ref for tag in case.tags}


def _tags_payload(case: Case) -> list[CaseTriggerTag]:
    return [
        {"id": str(tag.id), "ref": tag.ref, "name": tag.name, "color": tag.color}
        for tag in case.tags
    ]


async def _mentioned_users(
    session: AsyncSession, event: CaseEvent
) -> list[CaseTriggerMentionedUser]:
    """The people a ``user_mentioned`` event names, in the order mentioned.

    Read at dispatch, so the event stores no emails. A user deleted since is
    left out.
    """
    user_ids = UserMentionedEvent.model_validate(event.data).user_ids
    users = {
        user.id: user
        for user in await session.scalars(
            select(User).where(User.__table__.c.id.in_(user_ids))
        )
    }
    return [
        {
            "id": str(user.id),
            "email": user.email,
            "name": " ".join(filter(None, (user.first_name, user.last_name))) or None,
        }
        for user_id in user_ids
        if (user := users.get(user_id)) is not None
    ]


async def build_case_trigger_payload(
    session: AsyncSession, *, case: Case, event: CaseEvent
) -> CaseTriggerPayload:
    """Trigger inputs for a run started by a configured case trigger."""
    payload: CaseTriggerPayload = {
        "case_id": str(case.id),
        "event": {
            "id": str(event.id),
            "type": event.type.value,
            "data": event.data,
            "created_at": event.created_at.isoformat(),
            "user_id": str(event.user_id) if event.user_id else None,
            "wf_exec_id": event.data.get("wf_exec_id") if event.data else None,
        },
        "tags": _tags_payload(case),
        "workspace_id": str(case.workspace_id),
    }
    if event.type is CaseEventType.USER_MENTIONED:
        payload["mentioned_users"] = await _mentioned_users(session, event)
    return payload


def build_comment_workflow_payload(
    *, case: Case, event: CaseEvent, trigger: CaseCommentWorkflowTrigger
) -> CommentWorkflowPayload:
    """Trigger inputs for a workflow a user picked when posting a comment."""
    comment_id = str(trigger.comment_id)
    parent_id = str(trigger.parent_id) if trigger.parent_id is not None else None
    return {
        "case_id": str(case.id),
        "comment": trigger.comment,
        "comment_id": comment_id,
        "parent_id": parent_id,
        "thread_root_id": parent_id or comment_id,
        "is_reply": parent_id is not None,
        "text": trigger.comment,
        "workspace_id": str(case.workspace_id),
        "triggered_by": {
            "type": trigger.triggered_by_type,
            "user_id": str(trigger.triggered_by_user_id)
            if trigger.triggered_by_user_id is not None
            else None,
            "service_id": trigger.triggered_by_service_id,
        },
        "event": {
            "id": str(event.id),
            "type": event.type.value,
            "created_at": event.created_at.isoformat(),
            "user_id": str(event.user_id) if event.user_id else None,
        },
        "tags": _tags_payload(case),
    }


def _trigger_chain_id(trigger: CaseTrigger) -> uuid.UUID:
    """The ID this case trigger puts on the trigger chain of runs it starts.

    Uses the unified ``Trigger.id`` when linked, and falls back to
    ``CaseTrigger.id`` for unlinked online rows so they still cannot re-enter.
    """
    return trigger.trigger_id or trigger.id


def _trigger_in_chain(trigger: CaseTrigger, chain_ids: frozenset[uuid.UUID]) -> bool:
    """Whether this case trigger already appears in the writer's trigger chain.

    Checks both ``CaseTrigger.id`` and ``Trigger.id`` so an unlinked trigger
    that is linked while its run is in flight still cannot re-enter.
    """
    if trigger.id in chain_ids:
        return True
    return trigger.trigger_id is not None and trigger.trigger_id in chain_ids


def _parse_outbox_extras(
    row: CaseTriggerOutbox,
) -> tuple[CaseCommentWorkflowTrigger | None, tuple[uuid.UUID, ...] | None]:
    """Parse ``row.extras`` into ``(comment_workflow, trigger_chain)``.

    ``extras`` is ``None`` for a plain event with an empty chain, a
    ``{"trigger_chain": [...]}`` dict for a plain event made under a chain, or
    a serialized ``CaseCommentWorkflowTrigger`` (which carries its own
    ``trigger_chain``) for a comment that picked a workflow.

    Returns ``trigger_chain=None`` when persisted chain metadata cannot be
    parsed, so configured trigger dispatch fails closed rather than falling
    back to an unguarded empty chain.
    """
    if row.extras is None:
        return None, ()
    if not isinstance(row.extras, dict):
        logger.warning(
            "Skipping configured case triggers; non-mapping extras on outbox row",
            outbox_id=str(row.id),
            event_id=str(row.event_id),
        )
        return None, None
    if set(row.extras) == {"trigger_chain"}:
        try:
            parsed = CaseTriggerOutboxExtras.model_validate(row.extras)
        except ValidationError:
            logger.warning(
                "Skipping configured case triggers; invalid trigger chain on outbox row",
                outbox_id=str(row.id),
                event_id=str(row.event_id),
            )
            return None, None
        return None, tuple(parsed.trigger_chain)
    try:
        comment_workflow = CaseCommentWorkflowTrigger.model_validate(row.extras)
    except ValidationError:
        logger.warning(
            "Dropping invalid comment workflow fields from case trigger outbox row",
            outbox_id=str(row.id),
            event_id=str(row.event_id),
        )
        if "trigger_chain" in row.extras:
            try:
                salvaged = CaseTriggerOutboxExtras.model_validate(
                    {"trigger_chain": row.extras["trigger_chain"]}
                )
            except ValidationError:
                logger.warning(
                    "Skipping configured case triggers; invalid trigger chain on outbox row",
                    outbox_id=str(row.id),
                    event_id=str(row.event_id),
                )
                return None, None
            return None, tuple(salvaged.trigger_chain)
        return None, ()
    return comment_workflow, tuple(comment_workflow.trigger_chain)


class CaseTriggerRetryNotRecordedError(Exception):
    """A row failed and its retry delay could not be recorded.

    The row is ready again at once, so the batch must fail and back off rather
    than retry it in a tight loop.
    """

    def __init__(self, row_id: int) -> None:
        super().__init__(f"Could not record the retry delay of outbox row {row_id}")
        self.row_id = row_id


class CaseTriggerStartUnknownError(Exception):
    """Temporal could not say whether a run's start was accepted; retry later."""

    def __init__(self, wf_exec_id: WorkflowExecutionID) -> None:
        super().__init__(f"Could not settle the start of {wf_exec_id}")
        self.wf_exec_id = wf_exec_id


async def _lock_outbox_row(
    session: AsyncSession, row_id: int
) -> CaseTriggerOutbox | None:
    """Lock a row, or return None if it is gone or another dispatcher holds it."""
    return await session.scalar(
        select(CaseTriggerOutbox)
        .where(CaseTriggerOutbox.surrogate_id == row_id)
        .with_for_update(skip_locked=True)
    )


async def _load_event_and_case(
    session: AsyncSession, row: CaseTriggerOutbox
) -> tuple[CaseEvent, Case] | None:
    event = await session.scalar(
        select(CaseEvent).where(
            CaseEvent.id == row.event_id,
            CaseEvent.case_id == row.case_id,
            CaseEvent.workspace_id == row.workspace_id,
        )
    )
    if event is None:
        return None
    case = await session.scalar(
        select(Case)
        .options(selectinload(Case.tags))
        .where(Case.id == row.case_id, Case.workspace_id == row.workspace_id)
    )
    if case is None:
        return None
    return event, case


class CaseTriggerOutboxDispatcher:
    """Dispatch outbox rows, each in its own transactions.

    One dispatcher may handle several rows at once; rows share nothing but the
    role and entitlement caches.
    """

    def __init__(self, heartbeat: Callable[[], None] | None = None) -> None:
        self._heartbeat = heartbeat or (lambda: None)
        self._workspace_roles: dict[uuid.UUID, Role] = {}
        self._org_entitled: dict[uuid.UUID, bool] = {}
        self._org_targets_entitled: dict[uuid.UUID, bool] = {}

    async def dispatch_row(self, row_id: int) -> None:
        """Start every run for one outbox row, then delete the row.

        A picked comment workflow is settled in its own transaction first, and
        the row records that, so a retry for the sake of another run never
        handles it again. Configured triggers follow in a second transaction
        that deletes the row once every start was accepted.

        Another dispatcher holding the row's lock means it is already being
        handled, so the row is skipped. Transient failures raise and leave the
        row in place; it sits out batches for ``OUTBOX_RETRY_DELAY`` before the
        next attempt.
        """
        try:
            comment_error = await self._dispatch_comment_workflow(row_id)
            await self._dispatch_configured_triggers(
                row_id, delete_row=comment_error is None
            )
            if comment_error is not None:
                raise comment_error
        except Exception:
            try:
                await _touch_outbox_row(row_id)
            except Exception as e:
                raise CaseTriggerRetryNotRecordedError(row_id) from e
            raise

    async def _dispatch_comment_workflow(self, row_id: int) -> Exception | None:
        """Settle a row's picked comment workflow; return the error if it must retry."""
        async with get_async_session_bypass_rls_context_manager() as session:
            row = await _lock_outbox_row(session, row_id)
            if row is None:
                return None
            comment_workflow, _ = _parse_outbox_extras(row)
            if comment_workflow is None or comment_workflow.settled:
                return None
            if loaded := await _load_event_and_case(session, row):
                event, case = loaded
                role = await self._get_service_role(session, row.workspace_id)
                try:
                    await self._start_comment_workflow(
                        session,
                        role=role,
                        case=case,
                        event=event,
                        trigger=comment_workflow,
                    )
                except Exception as e:
                    await session.rollback()
                    return e
            row.extras = comment_workflow.model_copy(
                update={"settled": True}
            ).model_dump(mode="json")
            await session.commit()
            return None

    async def _dispatch_configured_triggers(
        self, row_id: int, *, delete_row: bool
    ) -> None:
        async with get_async_session_bypass_rls_context_manager() as session:
            row = await _lock_outbox_row(session, row_id)
            if row is None:
                return
            comment_workflow, trigger_chain = _parse_outbox_extras(row)
            if trigger_chain is None:
                logger.info(
                    CASE_TRIGGER_SKIPPED_EVENT,
                    reason="invalid_chain",
                    outbox_id=str(row.id),
                    event_id=str(row.event_id),
                    case_id=str(row.case_id),
                    workspace_id=str(row.workspace_id),
                )
            elif loaded := await _load_event_and_case(session, row):
                event, case = loaded
                role = await self._get_service_role(session, row.workspace_id)
                # Try every start before failing the row, so one run that
                # cannot start does not hold back the event's other runs.
                failures: list[Exception] = []
                await self._start_configured_triggers(
                    session,
                    role=role,
                    case=case,
                    event=event,
                    comment_workflow=comment_workflow,
                    trigger_chain=trigger_chain,
                    failures=failures,
                )
                if failures:
                    await session.rollback()
                    raise failures[0]
            # An overlapping attempt may still hold or have rolled back the
            # picked workflow, so the row goes only once that is settled.
            if delete_row and (comment_workflow is None or comment_workflow.settled):
                await session.delete(row)
            await session.commit()

    async def _start_configured_triggers(
        self,
        session: AsyncSession,
        *,
        role: Role,
        case: Case,
        event: CaseEvent,
        comment_workflow: CaseCommentWorkflowTrigger | None,
        trigger_chain: tuple[uuid.UUID, ...],
        failures: list[Exception],
    ) -> None:
        if len(trigger_chain) >= TRIGGER_CHAIN_MAX_LENGTH:
            logger.info(
                CASE_TRIGGER_SKIPPED_EVENT,
                reason="chain_limit",
                event_id=str(event.id),
                case_id=str(case.id),
                workspace_id=str(case.workspace_id),
                chain=[str(each) for each in trigger_chain],
            )
            return

        if not await self._has_case_addons_entitlement(session, role):
            logger.info(
                "Skipping configured case trigger dispatch; entitlement missing",
                event_id=str(event.id),
                workspace_id=str(case.workspace_id),
                organization_id=str(role.organization_id),
                entitlement=Entitlement.CASE_ADDONS.value,
            )
            return

        # Rows dispatch concurrently and may turn the same triggers offline;
        # a fixed order makes them lock those triggers in the same order.
        triggers = (
            await session.scalars(
                select(CaseTrigger)
                .where(online_trigger_filter(case.workspace_id, event.type))
                .order_by(CaseTrigger.id)
            )
        ).all()
        filter_tag_refs = _filter_tag_refs(case, event)
        matched = [
            trigger
            for trigger in triggers
            if not trigger.tag_filters
            or filter_tag_refs.intersection(trigger.tag_filters)
        ]
        if trigger_chain:
            chain_ids = frozenset(trigger_chain)
            eligible: list[CaseTrigger] = []
            for trigger in matched:
                if _trigger_in_chain(trigger, chain_ids):
                    logger.info(
                        CASE_TRIGGER_SKIPPED_EVENT,
                        reason="in_chain",
                        event_id=str(event.id),
                        case_id=str(case.id),
                        workspace_id=str(case.workspace_id),
                        case_trigger_id=str(trigger.id),
                        trigger_id=str(trigger.trigger_id)
                        if trigger.trigger_id is not None
                        else None,
                        chain=[str(each) for each in trigger_chain],
                    )
                    continue
                eligible.append(trigger)
            matched = eligible
        if not matched:
            return
        bound_targets = await self._bound_targets(session, role=role, triggers=matched)
        for trigger in matched:
            if (targets := bound_targets.get(trigger.id)) is not None:
                await self._start_bound_targets(
                    session,
                    role=role,
                    trigger=trigger,
                    targets=targets,
                    case=case,
                    event=event,
                    comment_workflow=comment_workflow,
                    trigger_chain=trigger_chain,
                    failures=failures,
                )
                continue
            # Today's path: the trigger starts its own workflow. One with no
            # workflow of its own starts nothing without ``trigger_targets``.
            if trigger.workflow_id is None:
                continue
            if (
                comment_workflow is not None
                and trigger.workflow_id == comment_workflow.workflow_id
            ):
                continue
            try:
                await self._start_trigger_workflow(
                    session,
                    role=role,
                    trigger=trigger,
                    case=case,
                    event=event,
                    trigger_chain=trigger_chain,
                )
            except Exception as e:
                failures.append(e)

    async def _bound_targets(
        self, session: AsyncSession, *, role: Role, triggers: Sequence[CaseTrigger]
    ) -> dict[uuid.UUID, list[Target]]:
        """The online targets of each trigger that starts them, by case trigger ID.

        A trigger starts its bound targets when the organization has
        ``trigger_targets`` and those targets are anything but its own
        workflow alone. Every other trigger is left out and runs today's code,
        which starts its own workflow. Without the entitlement nothing more is
        read, so only own workflows start.
        """
        linked = {
            trigger.trigger_id: trigger
            for trigger in triggers
            if trigger.trigger_id is not None
        }
        if not linked:
            return {}
        if not await self._has_trigger_targets_entitlement(session, role):
            return {}
        rows = await session.execute(
            select(
                TriggerBinding.trigger_id,
                TriggerBinding.id,
                TriggerBinding.target_type,
                TriggerBinding.workflow_id,
                TriggerBinding.agent_preset_id,
                TriggerBinding.instruction,
                Trigger.name,
            )
            .join(
                Trigger,
                and_(
                    Trigger.id == TriggerBinding.trigger_id,
                    Trigger.workspace_id == TriggerBinding.workspace_id,
                ),
            )
            .where(
                TriggerBinding.workspace_id == role.workspace_id,
                TriggerBinding.trigger_id.in_(linked),
                TriggerBinding.status == TriggerStatus.ONLINE.value,
                # Case events start built-in targets only.
                TriggerBinding.target_type.in_(KNOWN_TARGET_TYPES),
            )
            .order_by(TriggerBinding.trigger_id, TriggerBinding.id)
        )
        targets: dict[uuid.UUID, list[Target]] = {
            trigger_id: [] for trigger_id in linked
        }
        for (
            trigger_id,
            binding_id,
            target_type,
            workflow_id,
            preset_id,
            instruction,
            name,
        ) in rows.tuples():
            match TriggerTargetType(target_type):
                case TriggerTargetType.WORKFLOW if workflow_id is not None:
                    targets[trigger_id].append(
                        WorkflowTarget(
                            binding_id=binding_id,
                            workflow_id=workflow_id,
                            trigger_id=trigger_id,
                        )
                    )
                case TriggerTargetType.AGENT if (
                    preset_id is not None and instruction is not None
                ):
                    targets[trigger_id].append(
                        AgentTarget(
                            binding_id=binding_id,
                            agent_preset_id=preset_id,
                            instruction=instruction,
                            trigger_name=name,
                            trigger_id=trigger_id,
                        )
                    )
                case _:
                    # The table's check constraint rules this out.
                    continue
        return {
            linked[trigger_id].id: trigger_targets
            for trigger_id, trigger_targets in targets.items()
            if not _own_workflow_only(linked[trigger_id], trigger_targets)
        }

    async def _start_bound_targets(
        self,
        session: AsyncSession,
        *,
        role: Role,
        trigger: CaseTrigger,
        targets: Sequence[Target],
        case: Case,
        event: CaseEvent,
        comment_workflow: CaseCommentWorkflowTrigger | None,
        trigger_chain: Sequence[uuid.UUID],
        failures: list[Exception],
    ) -> None:
        """Start every bound target of one trigger through the shared start step.

        The occurrence key is the case event ID. The trigger's own workflow
        keeps today's run ID, so an event retried across a change of targets
        cannot start it twice. A target that can never start (a workflow with
        no valid published definition, a deleted preset) is logged and
        dropped; the others go ahead. A start that may work later is added to
        ``failures``, which keeps the row for another attempt.
        """
        if comment_workflow is not None:
            # The comment's picked workflow runs once, with the comment's
            # inputs, as on today's path.
            targets = [
                target
                for target in targets
                if not isinstance(target, WorkflowTarget)
                or target.workflow_id != comment_workflow.workflow_id
            ]
        if not targets:
            return
        published = await trigger_start.published_workflows(
            session,
            {t.workflow_id for t in targets if isinstance(t, WorkflowTarget)},
        )
        presets = await trigger_start.live_presets(
            session,
            {t.agent_preset_id for t in targets if isinstance(t, AgentTarget)},
        )
        payload = await build_case_trigger_payload(session, case=case, event=event)
        occurrence_key = str(event.id)
        executions: WorkflowExecutionsService | None = None
        for target in targets:
            self._heartbeat()
            log = logger.bind(
                event_id=str(event.id),
                binding_id=str(target.binding_id),
                trigger_id=str(target.trigger_id),
            )
            try:
                outcome: StartOutcome
                match target:
                    case WorkflowTarget():
                        if (workflow := published.get(target.workflow_id)) is None:
                            log.warning(
                                "Dropping case-triggered run; the workflow has no"
                                " valid published definition",
                                workflow_id=str(target.workflow_id),
                            )
                            continue
                        if executions is None:
                            executions = await WorkflowExecutionsService.connect(
                                role=role
                            )
                        outcome = await self._start_bound_workflow(
                            executions,
                            trigger=trigger,
                            target=target,
                            published=workflow,
                            event=event,
                            payload=dict(payload),
                            trigger_chain=trigger_chain,
                        )
                    case AgentTarget():
                        if target.agent_preset_id not in presets:
                            log.warning(
                                "Dropping case-triggered agent run; the agent"
                                " preset was deleted",
                                agent_preset_id=str(target.agent_preset_id),
                            )
                            continue
                        outcome = await self._start_bound_agent(
                            role=role,
                            target=target,
                            occurrence_key=occurrence_key,
                            payload=dict(payload),
                            trigger_chain=trigger_chain,
                        )
                log.info("Case trigger target started", outcome=outcome)
            except trigger_start.RETRYABLE_START_ERRORS as e:
                failures.append(e)
            except trigger_start.PERMANENT_START_ERRORS as e:
                log.error(
                    "Dropping case trigger target that cannot start",
                    error_type=type(e).__name__,
                    error=redact_sensitive_text(str(e)),
                )
            except Exception as e:
                failures.append(e)

    async def _start_bound_workflow(
        self,
        executions: WorkflowExecutionsService,
        *,
        trigger: CaseTrigger,
        target: WorkflowTarget,
        published: PublishedWorkflow,
        event: CaseEvent,
        payload: dict[str, Any],
        trigger_chain: Sequence[uuid.UUID],
    ) -> StartOutcome:
        if target.workflow_id == trigger.workflow_id:
            wf_exec_id = case_trigger_exec_id(event.id, target.workflow_id)
        else:
            wf_exec_id = trigger_start.trigger_exec_id(
                target.binding_id, str(event.id), target.workflow_id
            )
        return await trigger_start.start_workflow_target(
            executions,
            target=target,
            published=published,
            wf_exec_id=wf_exec_id,
            payload=payload,
            trigger_type=TriggerType.CASE,
            trigger_chain=extend_trigger_chain(trigger_chain, target.trigger_id),
        )

    async def _start_bound_agent(
        self,
        *,
        role: Role,
        target: AgentTarget,
        occurrence_key: str,
        payload: dict[str, Any],
        trigger_chain: Sequence[uuid.UUID],
    ) -> StartOutcome:
        message = trigger_start.build_agent_message(
            target.instruction, payload, AGENT_CASE_EVENT_NOTICE
        )
        # The instruction is the workspace's own text; it still must not pass
        # for a channel message's envelope.
        refuse_channel_envelope(message)
        async with AgentSessionService.with_session(role=role) as sessions:
            return await trigger_start.start_agent_target(
                sessions,
                target=target,
                occurrence_key=occurrence_key,
                message=message,
                trigger_chain=extend_trigger_chain(trigger_chain, target.trigger_id),
            )

    async def _get_service_role(
        self, session: AsyncSession, workspace_id: uuid.UUID
    ) -> Role:
        if role := self._workspace_roles.get(workspace_id):
            return role
        organization_id = await session.scalar(
            select(Workspace.organization_id).where(Workspace.id == workspace_id)
        )
        role = Role(
            type="service",
            workspace_id=workspace_id,
            organization_id=organization_id,
            user_id=None,
            service_id=CASE_TRIGGER_SERVICE_ID,
            scopes=SERVICE_PRINCIPAL_SCOPES[CASE_TRIGGER_SERVICE_ID],
        )
        self._workspace_roles[workspace_id] = role
        return role

    async def _has_case_addons_entitlement(
        self, session: AsyncSession, role: Role
    ) -> bool:
        if role.organization_id is None:
            logger.warning(
                "Skipping configured case trigger dispatch; service role has no organization",
                workspace_id=str(role.workspace_id),
            )
            return False
        if (entitled := self._org_entitled.get(role.organization_id)) is None:
            entitled = await is_org_entitled(
                session, role.organization_id, Entitlement.CASE_ADDONS
            )
            self._org_entitled[role.organization_id] = entitled
        return entitled

    async def _has_trigger_targets_entitlement(
        self, session: AsyncSession, role: Role
    ) -> bool:
        """Whether the organization may start targets other than own workflows.

        Cached per organization for the dispatcher's batch.
        """
        if role.organization_id is None:
            return False
        if (entitled := self._org_targets_entitled.get(role.organization_id)) is None:
            entitled = await is_org_entitled(
                session, role.organization_id, Entitlement.TRIGGER_TARGETS
            )
            self._org_targets_entitled[role.organization_id] = entitled
        return entitled

    async def _start_trigger_workflow(
        self,
        session: AsyncSession,
        *,
        role: Role,
        trigger: CaseTrigger,
        case: Case,
        event: CaseEvent,
        trigger_chain: Sequence[uuid.UUID],
    ) -> None:
        self._heartbeat()
        if trigger.workflow_id is None:
            raise ValueError(f"Case trigger {trigger.id} has no workflow of its own")
        wf_id = WorkflowUUID.new(trigger.workflow_id)
        defn = await WorkflowDefinitionsService(
            session, role=role
        ).get_definition_by_workflow_id(
            wf_id, load_relationships=False, load_workflow=True
        )
        if not defn:
            await self._disable_invalid_trigger(
                session, trigger, event, reason="missing workflow definition"
            )
            return
        if defn.workflow is None or defn.workflow.version != defn.version:
            await self._disable_invalid_trigger(
                session, trigger, event, reason="current workflow definition missing"
            )
            return
        if not defn.content:
            await self._disable_invalid_trigger(
                session, trigger, event, reason="missing workflow definition content"
            )
            return
        try:
            dsl = DSLInput.model_validate(defn.content)
        except (ValidationError, TracecatDSLError):
            await self._disable_invalid_trigger(
                session, trigger, event, reason="invalid workflow definition content"
            )
            return

        wf_exec_id = case_trigger_exec_id(event.id, trigger.workflow_id)
        service = await WorkflowExecutionsService.connect(role=role)
        try:
            await service.create_workflow_execution_wait_for_start(
                dsl=dsl,
                wf_id=wf_id,
                wf_exec_id=wf_exec_id,
                payload=await build_case_trigger_payload(
                    session, case=case, event=event
                ),
                trigger_type=TriggerType.CASE,
                registry_lock=RegistryLock.model_validate(defn.registry_lock)
                if defn.registry_lock
                else None,
                # The trigger row that lists this case trigger, if it has one.
                trigger_id=trigger.trigger_id,
                # Extend the writer's chain with Trigger.id (or CaseTrigger.id
                # when unlinked) so this trigger cannot re-enter itself.
                trigger_chain=extend_trigger_chain(
                    trigger_chain, _trigger_chain_id(trigger)
                ),
            )
        except WorkflowAlreadyStartedError:
            logger.info(
                "Case-triggered run already started",
                workflow_id=str(trigger.workflow_id),
                event_id=str(event.id),
                wf_exec_id=wf_exec_id,
            )
        except PERMANENT_START_ERRORS as e:
            logger.error(
                "Dropping case-triggered run that cannot start",
                workflow_id=str(trigger.workflow_id),
                event_id=str(event.id),
                wf_exec_id=wf_exec_id,
                error_type=type(e).__name__,
                error=redact_sensitive_text(str(e)),
            )

    async def _disable_invalid_trigger(
        self,
        session: AsyncSession,
        trigger: CaseTrigger,
        event: CaseEvent,
        *,
        reason: str,
    ) -> None:
        logger.warning(
            "Disabling invalid case trigger",
            workflow_id=str(trigger.workflow_id),
            event_id=str(event.id),
            reason=reason,
        )
        trigger.status = "offline"
        session.add(trigger)
        await session.flush()

    async def _start_comment_workflow(
        self,
        session: AsyncSession,
        *,
        role: Role,
        case: Case,
        event: CaseEvent,
        trigger: CaseCommentWorkflowTrigger,
    ) -> None:
        """Start a picked comment workflow, or record that it cannot run.

        Anything short of an accepted start settles the run ID: an earlier
        attempt of this row may have started the run and then lost its commit.
        Settling tells the two apart and makes sure a run that never started
        cannot start later.
        """
        self._heartbeat()
        service = await WorkflowExecutionsService.connect(role=role)
        started = await self._try_start_comment_workflow(
            session, service, role=role, case=case, event=event, trigger=trigger
        )
        if not started:
            match await service.settle_lost_start(trigger.wf_exec_id):
                case "unknown":
                    raise CaseTriggerStartUnknownError(trigger.wf_exec_id)
                case outcome:
                    started = outcome == "started"
        response_action_id = (
            trigger.case_activity_response_action_id or trigger.response_action_id
        )
        if response_action_id is not None:
            await record_response_dispatch(
                session,
                role,
                case.id,
                ResponseRunEvent(
                    response_action_id=response_action_id,
                    execution_id=trigger.wf_exec_id,
                ),
                origin=event,
                start_failed_at=None if started else datetime.now(UTC),
            )
        if not started:
            await session.execute(
                update(CaseComment)
                .where(
                    CaseComment.workspace_id == case.workspace_id,
                    CaseComment.id == trigger.comment_id,
                )
                .values(workflow_status=CaseCommentWorkflowStatus.FAILED.value)
            )
        if trigger.triggered_by_user_id is not None:
            await audit_comment_workflow_execution(
                session,
                role.model_copy(
                    update={
                        "user_id": trigger.triggered_by_user_id,
                        "service_id": trigger.triggered_by_service_id
                        or role.service_id,
                    }
                ),
                status=AuditEventStatus.SUCCESS
                if started
                else AuditEventStatus.FAILURE,
                workflow_id=trigger.workflow_id,
                case_id=case.id,
                comment_id=trigger.comment_id,
                parent_id=trigger.parent_id,
                wf_exec_id=trigger.wf_exec_id,
            )

    async def _try_start_comment_workflow(
        self,
        session: AsyncSession,
        service: WorkflowExecutionsService,
        *,
        role: Role,
        case: Case,
        event: CaseEvent,
        trigger: CaseCommentWorkflowTrigger,
    ) -> bool:
        """Return whether Temporal accepted the start; raise if it should retry."""
        log = logger.bind(
            workflow_id=str(trigger.workflow_id),
            event_id=str(event.id),
            wf_exec_id=trigger.wf_exec_id,
        )
        dsl: DSLInput | None = None
        registry_lock: RegistryLock | None = None
        trigger_defaults: dict[str, Any] = {}
        start_guard: AbstractAsyncContextManager[None] = nullcontext()
        record_agent_run: Callable[[], Awaitable[None]] | None = None
        if trigger.response_action_id is not None:
            # A registry action or an agent: runs as a one-step workflow
            response_actions = ResponseActionsService(session, role=role)
            try:
                target = await response_actions.build_run_target(
                    await response_actions.get_response_action(
                        trigger.response_action_id
                    ),
                    case_id=case.id,
                )
            except (TracecatNotFoundError, TracecatValidationError):
                log.warning("Comment response action missing or invalid")
                return False
            dsl, registry_lock = target.dsl, target.registry_lock
            # A start that fails must not leave the agent's session behind
            start_guard = response_actions.starting(target)
            record_agent_run = partial(
                response_actions.record_agent_run, target, trigger.wf_exec_id
            )
        else:
            defn = await WorkflowDefinitionsService(
                session, role=role
            ).get_definition_by_workflow_id(
                WorkflowUUID.new(trigger.workflow_id), load_relationships=False
            )
            try:
                dsl = (
                    DSLInput.model_validate(defn.content)
                    if defn and defn.content
                    else None
                )
            except (ValidationError, TracecatDSLError):
                dsl = None
            if defn is None or dsl is None:
                log.warning("Comment workflow definition missing or invalid")
                return False
            if defn.registry_lock:
                registry_lock = RegistryLock.model_validate(defn.registry_lock)
            trigger_defaults = await ResponseActionsService(
                session, role=role
            ).workflow_trigger_defaults(trigger.workflow_id)
        try:
            async with start_guard:
                await service.create_workflow_execution_wait_for_start(
                    dsl=dsl,
                    wf_id=WorkflowUUID.new(trigger.workflow_id),
                    wf_exec_id=trigger.wf_exec_id,
                    payload={
                        **trigger_defaults,
                        **build_comment_workflow_payload(
                            case=case, event=event, trigger=trigger
                        ),
                    },
                    trigger_type=TriggerType.CASE,
                    registry_lock=registry_lock,
                    trigger_chain=trigger.trigger_chain[:TRIGGER_CHAIN_MAX_LENGTH],
                )
        except WorkflowAlreadyStartedError:
            # The ID may be held by a tombstone from an earlier attempt that
            # lost its commit, rather than by the run itself.
            log.info("Comment workflow ID already taken")
            return False
        except PERMANENT_START_ERRORS as e:
            log.error(
                "Comment workflow cannot start",
                error_type=type(e).__name__,
                error=redact_sensitive_text(str(e)),
            )
            return False
        if record_agent_run is not None:
            await record_agent_run()
        return True
