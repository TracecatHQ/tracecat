"""Start a webhook's targets for one request, when its wait mode is off.

A webhook with wait mode off (``webhook.awaitable`` false) starts every online
target of its trigger, Workflows and Agents alike (decision 3c):

1. Record the request: one ``event_outbox`` row per event (one per NDJSON
   line), naming the webhook's trigger, with its lease already a minute ahead
   so the dispatcher leaves it alone, and commit.
2. Start every target in the request through the shared start step, with run
   IDs fixed by the binding and the event's random occurrence key, within
   ``START_TIMEOUT_SECONDS``.
3. Delete each row whose starts all landed. A row with a start that failed or
   ran out of time stays; the trigger dispatcher retries it once the lease
   runs out, with the same backoff and attempt cap as object storage. Per-binding
   outcomes are persisted in ``trigger_dispatch_outcome`` in the same
   transaction so retries skip already-terminal targets and preserve permanent
   drops even if a binding is later disabled; the shared run IDs also make any
   pre-commit crash retry a no-op for targets that already started.

A trigger extension's targets are never started here. A row with one is
handed to the trigger dispatcher once the request's own starts landed
(``_finish``), with inline binding outcomes persisted so the dispatcher starts
only the remaining targets and classifies the final row status across all of
them.

A request carries no identity of its own: a sender that sends it again makes a
new event with a new occurrence key, and its targets run again, as today.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import orjson
from sqlalchemy import delete, func, insert, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.session.service import (
    AgentSessionService,
    refuse_channel_envelope,
)
from tracecat.auth.types import Role
from tracecat.db.engine import get_async_session_bypass_rls_context_manager
from tracecat.db.models import EventOutbox
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.logger import logger
from tracecat.sanitization import redact_sensitive_text
from tracecat.triggers.chain import extend_trigger_chain
from tracecat.triggers.dispatch import (
    LAST_ERROR_MAX_LENGTH,
    LEASE,
    MAX_CONCURRENT_STARTS,
    START_TIMEOUT_SECONDS,
    report_finalizations,
)
from tracecat.triggers.dispatch_outcomes import (
    NO_ONLINE_BINDINGS_ERROR,
    build_row_finalization,
    payload_sensitive_values,
    persist_finalizations,
)
from tracecat.triggers.dispatch_types import (
    AgentTarget,
    BindingOutcome,
    BindingOutcomeStatus,
    ClaimedRow,
    ExtensionTarget,
    PublishedWorkflow,
    RowOutcome,
    StartOutcome,
    WorkflowTarget,
)
from tracecat.triggers.enums import TriggerKind, TriggerTargetType
from tracecat.triggers.extensions import load_trigger_extensions
from tracecat.triggers.handlers.webhook import (
    AGENT_WEBHOOK_NOTICE,
    WebhookEvent,
    WebhookTriggerHandler,
    store_webhook_event,
)
from tracecat.triggers.start import (
    PERMANENT_START_ERRORS,
    RETRYABLE_START_ERRORS,
    build_agent_message,
    live_presets,
    published_workflows,
    record_extension_skip,
    record_trigger_start,
    start_agent_target,
    start_workflow_target,
    trigger_exec_id,
    trigger_run_uuid,
    trigger_service_role,
)
from tracecat.webhooks.schemas import (
    WebhookTargetRun,
    WebhookTargetRunStatus,
    WebhookTargetsResponse,
)
from tracecat.workflow.executions.service import WorkflowExecutionsService

_HANDLER = WebhookTriggerHandler()
# One insert statement's share of a request: few enough rows to stay far
# under asyncpg's 32,767 bind parameters (7 per row), and a bounded amount of
# payload, since every event of an include_headers request repeats the raw body.
_INSERT_CHUNK_ROWS = 500
_INSERT_CHUNK_BYTES = 8 * 1024 * 1024
MAX_REQUEST_EVENTS = 1_000
"""Most events one request may queue: 8,000 NDJSON lines."""
MAX_EVENT_BYTES = 1024 * 1024
"""Most bytes one event may hold, so a dispatcher batch of 100 rows stays
bounded. With ``include_headers`` an event holds the body twice (parsed and
raw)."""
MAX_REQUEST_EVENT_BYTES = 16 * 1024 * 1024
"""Most bytes one request may queue. Every event of an ``include_headers``
request repeats the raw body, so an NDJSON body grows with its line count."""


class WebhookEventsTooLargeError(Exception):
    """A request's events exceed ``MAX_REQUEST_EVENTS``, ``MAX_EVENT_BYTES``
    or ``MAX_REQUEST_EVENT_BYTES``."""


@dataclass(frozen=True, slots=True)
class _RecordedEvent:
    """An ``event_outbox`` row this request wrote and holds the lease on."""

    id: int
    occurrence_key: str
    payload: dict[str, Any]
    lease_until: datetime
    """The ``next_attempt_at`` the insert set; it fences this request's finish."""


type _InlineTarget = WorkflowTarget | AgentTarget


@dataclass(frozen=True, slots=True)
class _StartAttempt:
    outcome: StartOutcome
    error: str | None = None


@dataclass(slots=True)
class _Context:
    """What the starts need, read once."""

    targets: dict[int, list[_InlineTarget]]
    hand_off: bool
    """Whether the trigger also feeds an installed extension's target type."""
    skipped_outcomes: tuple[BindingOutcome, ...]
    """Uninstalled extension targets skipped for every event of this request."""
    workflows: dict[uuid.UUID, PublishedWorkflow]
    live_presets: set[uuid.UUID]
    executions: WorkflowExecutionsService
    role: Role


async def start_webhook_targets(
    *,
    workspace_id: uuid.UUID,
    organization_id: uuid.UUID,
    trigger_id: uuid.UUID,
    events: Sequence[WebhookEvent],
) -> WebhookTargetsResponse:
    """Record a request's events and start the webhook's targets for each.

    The caller (the webhook route) has already checked the secret, status,
    method, IP allowlist and API key. Which targets start, and the
    ``trigger_targets`` check, is the dispatcher's own matching
    (``WebhookTriggerHandler.match_outbox_rows``), so a retry sees the same.

    Returns:
        One entry per (event, built-in target) started inline: ``started``,
        ``queued`` (the dispatcher retries it) or ``dropped`` (it can never
        start, such as a workflow that was never published). Installed trigger
        extension targets are handed off to the outbox dispatcher and omitted
        from ``runs``.

    Raises:
        WebhookEventsTooLargeError: The events exceed the request limits
            (``_insert_chunks``); nothing is queued.
    """
    chunks = _insert_chunks(events)
    role = trigger_service_role(workspace_id, organization_id)
    async with get_async_session_bypass_rls_context_manager() as session:
        recorded = await _record(session, workspace_id, trigger_id, chunks)
        context = await _load_context(session, recorded, role, trigger_id)

    deadline = asyncio.get_running_loop().time() + START_TIMEOUT_SECONDS
    slots = asyncio.Semaphore(MAX_CONCURRENT_STARTS)
    starts = [
        (event, target)
        for event in recorded
        for target in context.targets.get(event.id, [])
    ]
    results = await asyncio.gather(
        *(_start(event, target, context, slots, deadline) for event, target in starts),
        return_exceptions=True,
    )

    runs: list[WebhookTargetRun] = []
    errors: dict[int, list[str]] = {}
    binding_outcomes: dict[int, list[BindingOutcome]] = {
        event.id: list(context.skipped_outcomes) for event in recorded
    }
    for (event, target), result in zip(starts, results, strict=True):
        target_type = (
            TriggerTargetType.WORKFLOW
            if isinstance(target, WorkflowTarget)
            else TriggerTargetType.AGENT
        )
        if isinstance(result, BaseException):
            if not isinstance(result, Exception):
                raise result
            error = _error_text(result, payload=event.payload)
            logger.warning(
                "Webhook target did not start in the request; the dispatcher"
                " retries it",
                outbox_id=event.id,
                binding_id=str(target.binding_id),
                error=error,
            )
            errors.setdefault(event.id, []).append(
                f"binding {target.binding_id}: {error}"
            )
            binding_outcomes[event.id].append(
                BindingOutcome(
                    binding_id=target.binding_id,
                    trigger_id=target.trigger_id,
                    target_type=target_type,
                    status=BindingOutcomeStatus.RETRYABLE_FAILED,
                    error=error[:LAST_ERROR_MAX_LENGTH],
                )
            )
            status: WebhookTargetRunStatus = "queued"
        elif result.outcome == "dropped":
            status = "dropped"
            binding_outcomes[event.id].append(
                BindingOutcome(
                    binding_id=target.binding_id,
                    trigger_id=target.trigger_id,
                    target_type=target_type,
                    status=BindingOutcomeStatus.DROPPED,
                    error=result.error[:LAST_ERROR_MAX_LENGTH]
                    if result.error is not None
                    else None,
                )
            )
        else:
            status = "started"
            binding_outcomes[event.id].append(
                BindingOutcome(
                    binding_id=target.binding_id,
                    trigger_id=target.trigger_id,
                    target_type=target_type,
                    status=BindingOutcomeStatus.STARTED,
                )
            )
        record_trigger_start(target_type, status)
        runs.append(_run_entry(event, target, status))

    row_outcomes: dict[int, RowOutcome] = {}
    for event in recorded:
        per_event = binding_outcomes[event.id]
        if per_event:
            row_outcomes[event.id] = RowOutcome(binding_outcomes=tuple(per_event))
        elif not context.hand_off and event.id not in errors:
            row_outcomes[event.id] = RowOutcome(
                terminal_drop_reason="no_online_bindings",
                terminal_drop_error=NO_ONLINE_BINDINGS_ERROR,
            )

    async with get_async_session_bypass_rls_context_manager() as session:
        await _finish(
            session,
            recorded,
            errors,
            hand_off=context.hand_off,
            workspace_id=workspace_id,
            trigger_id=trigger_id,
            row_outcomes=row_outcomes,
        )
    return WebhookTargetsResponse(
        message="Webhook targets started",
        runs=runs,
    )


async def _record(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    trigger_id: uuid.UUID,
    chunks: Sequence[Sequence[WebhookEvent]],
) -> list[_RecordedEvent]:
    """Write one leased ``event_outbox`` row per event and commit.

    The row counts this request as its first attempt, and its lease keeps the
    dispatcher away while the request starts the targets. Rows go in chunks
    (``_insert_chunks``) in one transaction, so a body of many NDJSON lines
    stays under the driver's bind parameter limit and no one statement holds
    every payload.
    """
    recorded: list[_RecordedEvent] = []
    for chunk in chunks:
        payloads = {uuid.uuid4().hex: store_webhook_event(event) for event in chunk}
        result = await session.execute(
            insert(EventOutbox)
            .values(
                [
                    {
                        "workspace_id": workspace_id,
                        "kind": TriggerKind.WEBHOOK.value,
                        "trigger_id": trigger_id,
                        # A request has no identity of its own (module doc).
                        "occurrence_key": occurrence_key,
                        "payload": payload,
                        "attempts": 1,
                        # clock_timestamp, as the dispatcher's claim does:
                        # the lease value fences this request's finish.
                        "next_attempt_at": func.clock_timestamp() + LEASE,
                    }
                    for occurrence_key, payload in payloads.items()
                ]
            )
            .returning(
                EventOutbox.id,
                EventOutbox.occurrence_key,
                EventOutbox.next_attempt_at,
            )
        )
        recorded.extend(
            _RecordedEvent(
                id=row.id,
                occurrence_key=row.occurrence_key,
                payload=payloads[row.occurrence_key],
                lease_until=row.next_attempt_at,
            )
            for row in result
        )
    await session.commit()
    return sorted(recorded, key=lambda event: event.id)


def _insert_chunks(events: Sequence[WebhookEvent]) -> list[list[WebhookEvent]]:
    """Split events into insert statements of bounded rows and payload bytes.

    Raises:
        WebhookEventsTooLargeError: Too many events, one too large, or more
            than ``MAX_REQUEST_EVENT_BYTES`` in all.
    """
    if len(events) > MAX_REQUEST_EVENTS:
        raise WebhookEventsTooLargeError(
            f"The request would queue {len(events)} events; at most"
            f" {MAX_REQUEST_EVENTS} are allowed"
        )
    chunks: list[list[WebhookEvent]] = []
    chunk: list[WebhookEvent] = []
    chunk_bytes = 0
    total_bytes = 0
    for event in events:
        # Bytes as stored: the JSON text, encoded, inside its JSONB string.
        size = len(orjson.dumps(store_webhook_event(event)))
        if size > MAX_EVENT_BYTES:
            raise WebhookEventsTooLargeError(
                f"An event of the request holds {size} bytes; at most"
                f" {MAX_EVENT_BYTES} are allowed"
            )
        total_bytes += size
        if total_bytes > MAX_REQUEST_EVENT_BYTES:
            raise WebhookEventsTooLargeError(
                f"The request would queue more than {MAX_REQUEST_EVENT_BYTES}"
                " bytes of events"
            )
        if chunk and (
            len(chunk) >= _INSERT_CHUNK_ROWS or chunk_bytes + size > _INSERT_CHUNK_BYTES
        ):
            chunks.append(chunk)
            chunk, chunk_bytes = [], 0
        chunk.append(event)
        chunk_bytes += size
    if chunk:
        chunks.append(chunk)
    return chunks


async def _load_context(
    session: AsyncSession,
    recorded: Sequence[_RecordedEvent],
    role: Role,
    trigger_id: uuid.UUID,
) -> _Context:
    """Read the targets, published workflows and presets the starts need.

    Every event of a request is for the same trigger, so the targets are
    matched once, by the trigger, and shared: no query or row set grows with
    the number of events. They never depend on a row the dispatcher may
    already have delivered and deleted (a request that stalled past its
    lease), so no event is finished without its targets.
    """
    workspace_id = role.workspace_id
    if workspace_id is None:
        raise ValueError("A webhook start needs a workspace role")
    matched = await _HANDLER.match_trigger_targets(session, workspace_id, trigger_id)
    all_targets = [t for t in matched if not isinstance(t, ExtensionTarget)]
    extension_targets = [t for t in matched if isinstance(t, ExtensionTarget)]
    dispatchers = load_trigger_extensions().dispatchers
    hand_off = any(t.target_type in dispatchers for t in extension_targets)
    skipped_outcomes: list[BindingOutcome] = []
    if recorded and extension_targets and not hand_off:
        for ext_target in extension_targets:
            logger.warning(
                "Skipping webhook extension target; no dispatcher installed",
                workspace_id=str(workspace_id),
                trigger_id=str(trigger_id),
                binding_id=str(ext_target.binding_id),
                target_type=ext_target.target_type,
                event_count=len(recorded),
                reason="no_installed_dispatcher",
            )
            record_extension_skip(
                "no_installed_dispatcher", "webhook", count=len(recorded)
            )
            skipped_outcomes.append(
                BindingOutcome(
                    binding_id=ext_target.binding_id,
                    trigger_id=ext_target.trigger_id,
                    target_type=ext_target.target_type,
                    status=BindingOutcomeStatus.DROPPED,
                    error=(
                        "Skipped extension target: no dispatcher installed for "
                        f"{ext_target.target_type!r}"
                    ),
                )
            )
    return _Context(
        targets={event.id: all_targets for event in recorded},
        hand_off=hand_off,
        skipped_outcomes=tuple(skipped_outcomes),
        workflows=await published_workflows(
            session,
            {t.workflow_id for t in all_targets if isinstance(t, WorkflowTarget)},
        ),
        live_presets=await live_presets(
            session,
            {t.agent_preset_id for t in all_targets if isinstance(t, AgentTarget)},
        ),
        # Reads the workspace's run settings now, on this session, so the
        # starts never open a connection for them.
        executions=await WorkflowExecutionsService.connect(role=role, session=session),
        role=role,
    )


async def _start(
    event: _RecordedEvent,
    target: _InlineTarget,
    context: _Context,
    slots: asyncio.Semaphore,
    deadline: float,
) -> _StartAttempt:
    """Start one target, as the dispatcher does, before the request's deadline.

    Raises:
        TimeoutError: The deadline passed; the dispatcher retries the target.
        Exception: Any error a retry may fix; the dispatcher retries it.
    """
    async with asyncio.timeout_at(deadline), slots:
        try:
            if isinstance(target, WorkflowTarget):
                return await _start_workflow(event, target, context)
            return await _start_agent(event, target, context)
        except RETRYABLE_START_ERRORS:
            raise
        except PERMANENT_START_ERRORS as e:
            err = _error_text(e, payload=event.payload)
            logger.error(
                "Dropping webhook target that cannot start",
                outbox_id=event.id,
                binding_id=str(target.binding_id),
                error=err,
            )
            return _StartAttempt("dropped", err)


async def _start_workflow(
    event: _RecordedEvent, target: WorkflowTarget, context: _Context
) -> _StartAttempt:
    published = context.workflows.get(target.workflow_id)
    if published is None:
        logger.warning(
            "Dropping webhook run; the workflow has no valid published definition",
            outbox_id=event.id,
            binding_id=str(target.binding_id),
            workflow_id=str(target.workflow_id),
        )
        return _StartAttempt("dropped", "Workflow has no valid published definition")
    outcome = await start_workflow_target(
        context.executions,
        target=target,
        published=published,
        wf_exec_id=trigger_exec_id(
            target.binding_id, event.occurrence_key, target.workflow_id
        ),
        payload=_HANDLER.workflow_payload(event.payload, published),
        trigger_type=_HANDLER.trigger_type,
        trigger_chain=extend_trigger_chain((), target.trigger_id),
    )
    return _StartAttempt(outcome)


async def _start_agent(
    event: _RecordedEvent, target: AgentTarget, context: _Context
) -> _StartAttempt:
    if target.agent_preset_id not in context.live_presets:
        logger.warning(
            "Dropping webhook run; the agent preset was deleted",
            outbox_id=event.id,
            binding_id=str(target.binding_id),
            agent_preset_id=str(target.agent_preset_id),
        )
        return _StartAttempt("dropped", "Agent preset was deleted")
    message = build_agent_message(
        target.instruction,
        _HANDLER.agent_event(event.payload),
        AGENT_WEBHOOK_NOTICE,
    )
    # The instruction is the workspace's own text; it still must not pass for
    # a channel message's envelope.
    refuse_channel_envelope(message)
    async with AgentSessionService.with_session(role=context.role) as service:
        outcome = await start_agent_target(
            service,
            target=target,
            occurrence_key=event.occurrence_key,
            message=message,
            trigger_chain=extend_trigger_chain((), target.trigger_id),
        )
    return _StartAttempt(outcome)


async def _finish(
    session: AsyncSession,
    recorded: Sequence[_RecordedEvent],
    errors: dict[int, list[str]],
    *,
    hand_off: bool,
    workspace_id: uuid.UUID,
    trigger_id: uuid.UUID,
    row_outcomes: dict[int, RowOutcome],
) -> None:
    """Delete the rows whose starts all landed; leave the rest to the dispatcher.

    With ``hand_off``, a row whose starts all landed is not deleted but made
    ready now, with its attempt given back, for the dispatcher to start the
    extension targets. Fenced on this request's lease, like the dispatcher's
    finish: a row the dispatcher claimed since (only after the lease ran out)
    is its now. All fenced rows (deleted, handed off, or retained for retry)
    persist their known per-binding outcomes in the same transaction and emit
    delivery metrics (for deleted rows) and terminal-drop alerts after commit.
    """
    delivered = [
        (event.id, event.lease_until) for event in recorded if event.id not in errors
    ]
    fenced_deleted: set[int] = set()
    fenced_retained: set[int] = set()
    if delivered and hand_off:
        fenced_retained.update(
            (
                await session.scalars(
                    update(EventOutbox)
                    .where(
                        tuple_(EventOutbox.id, EventOutbox.next_attempt_at).in_(
                            delivered
                        )
                    )
                    .values(
                        attempts=EventOutbox.attempts - 1, next_attempt_at=func.now()
                    )
                    .returning(EventOutbox.id)
                    .execution_options(synchronize_session=False)
                )
            ).all()
        )
    elif delivered:
        fenced_deleted = set(
            (
                await session.scalars(
                    delete(EventOutbox)
                    .where(
                        tuple_(EventOutbox.id, EventOutbox.next_attempt_at).in_(
                            delivered
                        )
                    )
                    .returning(EventOutbox.id)
                    .execution_options(synchronize_session=False)
                )
            ).all()
        )
    for event in recorded:
        if (event_errors := errors.get(event.id)) is None:
            continue
        # The row keeps its lease: the dispatcher picks it up when it runs
        # out, about a minute after the request, as after a first failed
        # attempt.
        updated_id = await session.scalar(
            update(EventOutbox)
            .where(
                EventOutbox.id == event.id,
                EventOutbox.next_attempt_at == event.lease_until,
            )
            .values(last_error="; ".join(event_errors)[:LAST_ERROR_MAX_LENGTH])
            .returning(EventOutbox.id)
        )
        if updated_id is not None:
            fenced_retained.add(updated_id)
    finalizations = [
        build_row_finalization(
            ClaimedRow(
                id=event.id,
                workspace_id=workspace_id,
                kind=TriggerKind.WEBHOOK.value,
                source_id=None,
                occurrence_key=event.occurrence_key,
                payload=event.payload,
                attempts=1,
                lease_until=event.lease_until,
                trigger_id=trigger_id,
            ),
            row_outcomes[event.id],
            {},
            is_deleted=event.id in fenced_deleted,
            is_stopped=False,
        )
        for event in recorded
        if event.id in row_outcomes
        and (event.id in fenced_deleted or event.id in fenced_retained)
    ]
    if finalizations:
        await persist_finalizations(session, finalizations)
    await session.commit()
    if finalizations:
        report_finalizations(finalizations)


def _run_entry(
    event: _RecordedEvent, target: _InlineTarget, status: WebhookTargetRunStatus
) -> WebhookTargetRun:
    """The response entry for one target: its fixed run ID and how it went.

    The caller is outside the workspace, so it gets no binding or preset IDs;
    the workflow ID is in the run ID anyway.
    """
    if isinstance(target, WorkflowTarget):
        return WebhookTargetRun(
            target_type=TriggerTargetType.WORKFLOW.value,
            status=status,
            wf_id=WorkflowUUID.new(target.workflow_id).short(),
            wf_exec_id=trigger_exec_id(
                target.binding_id, event.occurrence_key, target.workflow_id
            ),
        )
    return WebhookTargetRun(
        target_type=TriggerTargetType.AGENT.value,
        status=status,
        session_id=str(trigger_run_uuid(target.binding_id, event.occurrence_key)),
    )


def _error_text(
    error: BaseException,
    *,
    payload: dict[str, object] | None = None,
) -> str:
    """An error for logs and ``last_error``, with credentials and payload values redacted."""
    sensitive_values = payload_sensitive_values(payload) if payload is not None else ()
    return redact_sensitive_text(
        f"{type(error).__name__}: {error}",
        sensitive_values=sensitive_values,
    )
