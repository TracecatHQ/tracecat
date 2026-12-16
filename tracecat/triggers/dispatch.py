"""Start the Workflow and Agent runs that queued trigger events are waiting for.

One batch is four short steps, and no connection or transaction is held while
Temporal is called:

1. Pick up to 100 ready rows, taking each workspace's oldest rows in turn.
2. Claim them: move ``next_attempt_at`` a lease ahead and count the attempt,
   only for rows still ready. Commit.
3. Look up, once per batch, the online bindings each row matches (an
   ``object_storage`` row by its source and key, a ``table`` row by the
   trigger it was written for), each workspace's entitlement for the row's
   kind, the published workflow definitions and the
   agent presets. Then start every target in parallel, each with a fixed run
   ID derived from the occurrence key and the binding, so a repeated start
   (after a crash, a retry or a redelivered event) is rejected by Temporal and
   counts as done.
4. Delete each row whose starts were all accepted. Save the error on the
   others and set their next attempt with exponential backoff; after the
   attempt cap, stop the row (``next_attempt_at = NULL``) and keep it.

A dispatcher that dies after claiming leaves the rows to become ready again
when the lease runs out.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass, field
from datetime import timedelta

from opentelemetry import metrics
from sqlalchemy import and_, delete, func, select, text, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.session.service import (
    AgentSessionService,
    refuse_channel_envelope,
)
from tracecat.auth.types import Role
from tracecat.db.engine import get_async_session_bypass_rls_context_manager
from tracecat.db.models import EventOutbox, Workspace
from tracecat.db.rls import set_rls_context
from tracecat.logger import logger
from tracecat.sanitization import redact_sensitive_text
from tracecat.tiers.access import is_org_entitled
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.chain import extend_trigger_chain
from tracecat.triggers.dispatch_outcomes import (
    ENTITLEMENT_MISSING_ERROR,
    FINAL_ATTEMPT_DEADLINE_ERROR,
    RowFinalization,
    build_lease_expired_finalization,
    build_row_finalization,
    persist_finalizations,
    target_type_name,
)
from tracecat.triggers.dispatch_types import (
    AgentTarget,
    Backlog,
    BatchResult,
    BindingOutcome,
    BindingOutcomeStatus,
    ClaimedBatch,
    ClaimedRow,
    ExtensionTarget,
    PublishedWorkflow,
    RowDeliveryStatus,
    RowOutcome,
    StartAttempt,
    Target,
    TerminalDropReason,
    WorkflowTarget,
)
from tracecat.triggers.enums import TriggerKind
from tracecat.triggers.extensions import OutboxHandler, load_trigger_extensions
from tracecat.triggers.handlers import TRIGGER_HANDLERS, get_handler
from tracecat.triggers.handlers.base import KNOWN_TRIGGER_KINDS
from tracecat.triggers.start import (
    PERMANENT_START_ERRORS,
    RETRYABLE_START_ERRORS,
    ExtensionSkipReason,
    build_agent_message,
    live_presets,
    published_workflows,
    record_extension_skip,
    record_trigger_start,
    start_agent_target,
    start_workflow_target,
    trigger_exec_id,
    trigger_service_role,
)
from tracecat.workflow.executions.service import WorkflowExecutionsService

BATCH_SIZE = 100
LEASE = timedelta(seconds=60)
"""How long a claimed row stays out of other batches. Outlasts a batch's starts."""
RETRY_BASE_DELAY = timedelta(seconds=60)
RETRY_MAX_DELAY = timedelta(hours=1)
MAX_ATTEMPTS = 8
"""Attempts before a row stops retrying; about two hours of backoff in all."""
MAX_CONCURRENT_STARTS = 16
"""Starts in flight per batch."""
MAX_CONCURRENT_AGENT_STARTS = 16
"""Agent starts in flight across every batch that shares one limit.

Each agent start holds a database connection while it runs, so this bounds
the connections agent starts take however many batches run at once.
"""
START_TIMEOUT_SECONDS = 30.0
"""A start still unanswered after this fails the row; the retry is safe."""
BATCH_START_DEADLINE_SECONDS = 300.0
"""No new start begins after this; well inside the batch activity's timeout.

A row whose targets never began is released without spending an attempt, so
slow failing targets ahead of it cannot use up its attempts.
"""
LAST_ERROR_MAX_LENGTH = 2_000
LEASE_EXPIRED_ERROR = "The last attempt's lease ran out before it finished"

_METER = metrics.get_meter("tracecat.triggers")
_ROWS = _METER.create_counter(
    "triggers.dispatch.rows",
    description=(
        "Outbox rows finished by the trigger dispatcher, by outcome: delivered "
        "(row deleted), retrying (left for another attempt) or stopped (attempt "
        "cap reached)."
    ),
)
_DELIVERY_OUTCOMES = _METER.create_counter(
    "triggers.dispatch.delivery_outcomes",
    description=(
        "Terminal outbox rows classified by per-binding delivery outcome: "
        "delivered, partial, or undelivered."
    ),
)
_TERMINAL_DROPS = _METER.create_counter(
    "triggers.dispatch.terminal_drops",
    description=(
        "Terminal trigger dispatch drops or attempt-cap stops requiring "
        "owner attention."
    ),
)
_OLDEST_READY_AGE = _METER.create_gauge(
    "triggers.outbox.oldest_ready_age",
    unit="s",
    description="How long the oldest ready outbox row has waited; 0 when none.",
)
_STOPPED_ROWS = _METER.create_gauge(
    "triggers.outbox.stopped_rows",
    description="Outbox rows that hit the attempt cap and no longer retry.",
)


@dataclass(frozen=True, slots=True)
class _FinishSummary:
    """Terminal row counts produced by ``TriggerOutboxDispatcher._finish``."""

    stopped: int
    partial: int
    undelivered: int


_WARNING_DROP_REASONS: frozenset[TerminalDropReason] = frozenset(
    {"entitlement_missing"}
)


def _emit_terminal_drop_alert(
    *,
    outbox_id: int,
    workspace_id: uuid.UUID,
    kind: str,
    trigger_id: uuid.UUID | None,
    occurrence_key: str,
    delivery_status: RowDeliveryStatus,
    reason: TerminalDropReason,
    attempts: int,
    dropped_binding_ids: Sequence[uuid.UUID],
    started_binding_ids: Sequence[uuid.UUID],
    error: str | None = None,
) -> None:
    """Emit structured owner-alert log and metric for a terminal drop or stop.

    The trigger dispatcher has no external owner-notification channel; expected
    entitlement drops log at warning level while real start, handler, and
    attempt-cap failures log at error level, and all increment
    ``triggers.dispatch.terminal_drops``.
    """
    _TERMINAL_DROPS.add(
        1,
        {"reason": reason, "delivery_status": delivery_status.value},
    )
    message = (
        "Trigger event stopped retrying after the attempt cap"
        if reason == "attempt_cap_reached"
        else "Trigger event delivery suffered a terminal drop"
    )
    log_fn = logger.warning if reason in _WARNING_DROP_REASONS else logger.error
    log_fn(
        message,
        alert_type="trigger_dispatch_terminal_drop",
        outbox_id=outbox_id,
        workspace_id=str(workspace_id),
        kind=kind,
        trigger_id=str(trigger_id) if trigger_id is not None else None,
        occurrence_key=occurrence_key,
        delivery_status=delivery_status.value,
        reason=reason,
        attempts=attempts,
        dropped_binding_ids=sorted(str(b) for b in dropped_binding_ids),
        started_binding_ids=sorted(str(b) for b in started_binding_ids),
        error=redact_sensitive_text(error)[:LAST_ERROR_MAX_LENGTH]
        if error is not None
        else None,
    )


def report_finalizations(
    finalizations: Sequence[RowFinalization],
) -> tuple[int, int]:
    """Emit delivery outcome metrics and terminal-drop alerts after commit.

    Returns ``(partial, undelivered)`` counts across terminal rows.
    """
    partial = 0
    undelivered = 0
    for fin in finalizations:
        _DELIVERY_OUTCOMES.add(1, {"status": fin.delivery_status.value})
        if fin.delivery_status is RowDeliveryStatus.PARTIAL:
            partial += 1
        elif fin.delivery_status is RowDeliveryStatus.UNDELIVERED:
            undelivered += 1
        if fin.alert_reason is not None:
            _emit_terminal_drop_alert(
                outbox_id=fin.outbox_id,
                workspace_id=fin.workspace_id,
                kind=fin.kind,
                trigger_id=fin.trigger_id,
                occurrence_key=fin.occurrence_key,
                delivery_status=fin.delivery_status,
                reason=fin.alert_reason,
                attempts=fin.attempts,
                dropped_binding_ids=fin.alert_dropped_ids,
                started_binding_ids=fin.alert_started_ids,
                error=fin.alert_error,
            )
    return partial, undelivered


class StartDeferred(Exception):
    """The batch's start deadline passed before this start began."""


# Every workspace that has outbox rows, by a skip scan of the dispatch index:
# two index probes per workspace, however many rows each holds.
_WORKSPACES_WITH_ROWS = """
    WITH RECURSIVE ws AS (
        (SELECT workspace_id FROM event_outbox ORDER BY workspace_id LIMIT 1)
        UNION ALL
        SELECT (
            SELECT o.workspace_id FROM event_outbox o
            WHERE o.workspace_id > ws.workspace_id
            ORDER BY o.workspace_id LIMIT 1
        )
        FROM ws WHERE ws.workspace_id IS NOT NULL
    )
"""

# Each workspace's ready rows, oldest first, one workspace after another, so a
# burst in one workspace cannot fill a batch ahead of the others. The walk
# visits each workspace that has rows (two index probes each), and each
# workspace reads at most one batch through ``ix_event_outbox_dispatch``.
# Cost follows the number of workspaces with rows, not the number of rows.
_PICK_READY_ROWS = text(
    _WORKSPACES_WITH_ROWS
    + """
    SELECT t.id
    FROM ws
    CROSS JOIN LATERAL (
        SELECT o.id, o.next_attempt_at,
               row_number() OVER (ORDER BY o.next_attempt_at, o.id) AS turn
        FROM event_outbox o
        WHERE o.workspace_id = ws.workspace_id
          AND o.next_attempt_at <= now()
        ORDER BY o.next_attempt_at, o.id
        LIMIT :limit
    ) t
    WHERE ws.workspace_id IS NOT NULL
    ORDER BY t.turn, t.next_attempt_at, t.id
    LIMIT :limit
    """
)

# The same workspace walk, for the alert inputs. The oldest ready row is one
# index probe per workspace, cheap enough for every poll. Counting stopped rows
# reads each one (they are kept until a purge exists), so it runs less often.
_READ_READY = text(
    _WORKSPACES_WITH_ROWS
    + """
    SELECT
        min(ready.next_attempt_at) IS NOT NULL AS has_ready,
        coalesce(extract(epoch FROM now() - min(ready.next_attempt_at)), 0)
            AS oldest_ready_age
    FROM ws
    LEFT JOIN LATERAL (
        SELECT o.next_attempt_at FROM event_outbox o
        WHERE o.workspace_id = ws.workspace_id AND o.next_attempt_at <= now()
        ORDER BY o.next_attempt_at LIMIT 1
    ) ready ON true
    WHERE ws.workspace_id IS NOT NULL
    """
)
_COUNT_STOPPED = text(
    _WORKSPACES_WITH_ROWS
    + """
    SELECT coalesce(sum(stopped.n), 0)
    FROM ws
    CROSS JOIN LATERAL (
        SELECT count(*) AS n FROM event_outbox o
        WHERE o.workspace_id = ws.workspace_id AND o.next_attempt_at IS NULL
    ) stopped
    WHERE ws.workspace_id IS NOT NULL
    """
)


@dataclass(slots=True)
class BatchContext:
    """Everything a batch looked up once, read by every start."""

    targets: dict[int, list[Target]] = field(default_factory=dict)
    skipped_outcomes: dict[int, list[BindingOutcome]] = field(default_factory=dict)
    """Matched extension targets skipped during matching (uninstalled/mismatched)."""
    entitled: set[tuple[uuid.UUID, str]] = field(default_factory=set)
    """(workspace, event kind) pairs whose organization has the kind's feature."""
    roles: dict[uuid.UUID, Role] = field(default_factory=dict)
    workflows: dict[uuid.UUID, PublishedWorkflow] = field(default_factory=dict)
    executions: dict[uuid.UUID, WorkflowExecutionsService] = field(default_factory=dict)
    live_presets: set[uuid.UUID] = field(default_factory=set)
    match_errors: dict[int, Exception] = field(default_factory=dict)
    prepared: dict[tuple[uuid.UUID, str], object] = field(default_factory=dict)
    prepare_errors: dict[tuple[uuid.UUID, str], Exception] = field(default_factory=dict)


def find_outbox_handler(kind: str) -> OutboxHandler | None:
    """The handler of a built-in kind, or of one an installed extension adds."""
    if kind in KNOWN_TRIGGER_KINDS:
        return get_handler(TriggerKind(kind))
    return load_trigger_extensions().handlers.get(kind)


def retry_delay(attempts: int) -> timedelta:
    """Backoff after a failed attempt: 60 s, doubling, at most an hour."""
    return min(RETRY_BASE_DELAY * 2 ** max(attempts - 1, 0), RETRY_MAX_DELAY)


def _error_text(error: BaseException) -> str:
    """An error for logs and ``last_error``, with credentials redacted.

    Provider and HTTP errors can echo part of an API key or a signed URL.
    """
    return redact_sensitive_text(f"{type(error).__name__}: {error}")


async def pick_ready_rows(session: AsyncSession, limit: int = BATCH_SIZE) -> list[int]:
    """The IDs of the next rows to dispatch, fair across workspaces."""
    result = await session.scalars(_PICK_READY_ROWS, {"limit": limit})
    return list(result.all())


async def claim_rows(session: AsyncSession, row_ids: Sequence[int]) -> list[ClaimedRow]:
    """Take the lease on the rows that are still ready, and commit.

    Another dispatcher that picked the same rows claims only those this one
    did not: a claimed row is no longer ready. A row that comes back ready
    with its attempts used up lost its final attempt's lease (a crash), so it
    is stopped here with a row-level dropped outcome and alert instead of
    claimed again.
    """
    if not row_ids:
        return []
    ids = list(row_ids)
    still_ready = and_(
        EventOutbox.id.in_(ids), EventOutbox.next_attempt_at <= func.now()
    )
    stopped_rows = (
        (
            await session.execute(
                update(EventOutbox)
                .where(still_ready, EventOutbox.attempts >= MAX_ATTEMPTS)
                .values(
                    next_attempt_at=None,
                    last_error=func.coalesce(
                        EventOutbox.last_error, LEASE_EXPIRED_ERROR
                    ),
                )
                .returning(
                    EventOutbox.id,
                    EventOutbox.workspace_id,
                    EventOutbox.kind,
                    EventOutbox.trigger_id,
                    EventOutbox.occurrence_key,
                    EventOutbox.attempts,
                    EventOutbox.last_error,
                )
            )
        )
        .tuples()
        .all()
    )
    stopped_finalizations = [
        build_lease_expired_finalization(
            outbox_id=outbox_id,
            workspace_id=workspace_id,
            kind=kind,
            trigger_id=trigger_id,
            occurrence_key=occurrence_key,
            attempts=attempts,
            last_error=(last_error or LEASE_EXPIRED_ERROR)[:LAST_ERROR_MAX_LENGTH],
        )
        for (
            outbox_id,
            workspace_id,
            kind,
            trigger_id,
            occurrence_key,
            attempts,
            last_error,
        ) in stopped_rows
    ]
    if stopped_finalizations:
        await persist_finalizations(session, stopped_finalizations)
    result = await session.execute(
        update(EventOutbox)
        .where(still_ready, EventOutbox.attempts < MAX_ATTEMPTS)
        .values(
            # clock_timestamp, not now(): each claim's lease is a distinct
            # value, so it can fence that claim's finish.
            next_attempt_at=func.clock_timestamp() + LEASE,
            attempts=EventOutbox.attempts + 1,
        )
        .returning(
            EventOutbox.id,
            EventOutbox.workspace_id,
            EventOutbox.kind,
            EventOutbox.source_id,
            EventOutbox.occurrence_key,
            EventOutbox.payload,
            EventOutbox.attempts,
            EventOutbox.next_attempt_at,
            EventOutbox.chain,
            EventOutbox.trigger_id,
        )
    )
    claimed = {
        row.id: ClaimedRow(
            id=row.id,
            workspace_id=row.workspace_id,
            kind=row.kind,
            source_id=row.source_id,
            occurrence_key=row.occurrence_key,
            payload=row.payload,
            attempts=row.attempts,
            lease_until=row.next_attempt_at,
            chain=tuple(row.chain),
            trigger_id=row.trigger_id,
        )
        for row in result
    }
    await session.commit()
    if stopped_finalizations:
        report_finalizations(stopped_finalizations)
    # Keep the pick's order, so starts queue in workspace turns.
    return [claimed[row_id] for row_id in ids if row_id in claimed]


async def read_backlog(session: AsyncSession, *, count_stopped: bool) -> Backlog:
    """The alert inputs, also used to tell whether any row is ready."""
    ready = (await session.execute(_READ_READY)).one()
    stopped = await session.scalar(_COUNT_STOPPED) if count_stopped else None
    return Backlog(
        has_ready_rows=bool(ready.has_ready),
        oldest_ready_age_seconds=float(ready.oldest_ready_age),
        stopped_rows=None if stopped is None else int(stopped),
    )


def record_backlog(backlog: Backlog) -> None:
    _OLDEST_READY_AGE.set(backlog.oldest_ready_age_seconds)
    if backlog.stopped_rows is not None:
        _STOPPED_ROWS.set(backlog.stopped_rows)


async def _run_workspace_scoped[T](
    session: AsyncSession,
    *,
    org_id: uuid.UUID | None,
    workspace_id: uuid.UUID,
    fn: Callable[[], Awaitable[T]],
) -> T:
    """Run an extension DB callback inside a workspace-RLS savepoint."""
    try:
        async with session.begin_nested():
            await set_rls_context(
                session, org_id=org_id, workspace_id=workspace_id, bypass=False
            )
            return await fn()
    finally:
        await set_rls_context(session, org_id=None, workspace_id=None, bypass=True)


async def _matching_targets(
    session: AsyncSession,
    row_ids: Sequence[int],
    *,
    rows: Sequence[ClaimedRow] | None = None,
    match_errors: dict[int, Exception] | None = None,
    skipped_outcomes: dict[int, list[BindingOutcome]] | None = None,
) -> dict[int, list[Target]]:
    """Each row's online bindings whose trigger matches it, one query per kind."""
    extensions = load_trigger_extensions()
    workspace_by_row = (
        {row.id: row.workspace_id for row in rows} if rows is not None else None
    )
    queries: list[tuple[OutboxHandler, Sequence[int], uuid.UUID | None]] = []
    if rows is not None:
        ids_by_kind: dict[str, list[int]] = {}
        ext_ids: dict[tuple[str, uuid.UUID], list[int]] = {}
        for row in rows:
            if row.kind in KNOWN_TRIGGER_KINDS:
                ids_by_kind.setdefault(row.kind, []).append(row.id)
            else:
                ext_ids.setdefault((row.kind, row.workspace_id), []).append(row.id)
        for kind, kind_row_ids in ids_by_kind.items():
            queries.append((get_handler(TriggerKind(kind)), kind_row_ids, None))
        for (kind, ws_id), ws_row_ids in ext_ids.items():
            if (handler := extensions.handlers.get(kind)) is not None:
                queries.append((handler, ws_row_ids, ws_id))
    else:
        queries = [
            (handler, row_ids, None)
            for handler in (*TRIGGER_HANDLERS.values(), *extensions.handlers.values())
        ]
    targets: dict[int, list[Target]] = {}
    skipped_targets: dict[
        tuple[
            uuid.UUID,
            uuid.UUID | None,
            uuid.UUID,
            uuid.UUID,
            str,
            ExtensionSkipReason,
        ],
        tuple[int, int],
    ] = {}
    for handler, kind_row_ids, scope_ws in queries:
        if scope_ws is not None:
            try:
                matched = await _run_workspace_scoped(
                    session,
                    org_id=None,
                    workspace_id=scope_ws,
                    fn=lambda h=handler, ids=kind_row_ids: h.match_outbox_rows(
                        session, ids
                    ),
                )
            except Exception as exc:
                if match_errors is not None:
                    for row_id in kind_row_ids:
                        match_errors[row_id] = exc
                continue
        else:
            matched = await handler.match_outbox_rows(session, kind_row_ids)
        for row_id, row_targets in matched.items():
            row_ws = None if workspace_by_row is None else workspace_by_row.get(row_id)
            startable: list[Target] = []
            for t in row_targets:
                if not isinstance(t, ExtensionTarget):
                    startable.append(t)
                    continue
                if row_ws is not None and t.workspace_id != row_ws:
                    skip_key = (
                        row_ws,
                        t.workspace_id,
                        t.trigger_id,
                        t.binding_id,
                        t.target_type,
                        "workspace_mismatch",
                    )
                    skip_error = "Skipped extension target: workspace mismatch"
                elif t.target_type not in extensions.dispatchers:
                    skip_key = (
                        t.workspace_id,
                        None,
                        t.trigger_id,
                        t.binding_id,
                        t.target_type,
                        "no_installed_dispatcher",
                    )
                    skip_error = (
                        "Skipped extension target: no dispatcher installed for "
                        f"{t.target_type!r}"
                    )
                else:
                    startable.append(t)
                    continue
                prev = skipped_targets.get(skip_key)
                skipped_targets[skip_key] = (
                    (row_id, 1) if prev is None else (prev[0], prev[1] + 1)
                )
                if skipped_outcomes is not None:
                    row_skips = skipped_outcomes.setdefault(row_id, [])
                    if all(bo.binding_id != t.binding_id for bo in row_skips):
                        row_skips.append(
                            BindingOutcome(
                                binding_id=t.binding_id,
                                trigger_id=t.trigger_id,
                                target_type=t.target_type,
                                status=BindingOutcomeStatus.DROPPED,
                                error=skip_error,
                            )
                        )
            if startable:
                existing_list = targets.setdefault(row_id, [])
                seen_bindings = {target.binding_id for target in existing_list}
                for target in startable:
                    if target.binding_id not in seen_bindings:
                        seen_bindings.add(target.binding_id)
                        existing_list.append(target)
    for (
        ws_id,
        target_ws_id,
        trigger_id,
        binding_id,
        target_type,
        reason,
    ), (sample_outbox_id, row_count) in skipped_targets.items():
        if reason == "workspace_mismatch":
            logger.warning(
                "Skipping extension trigger target; workspace mismatch",
                sample_outbox_id=sample_outbox_id,
                row_count=row_count,
                workspace_id=str(ws_id),
                target_workspace_id=str(target_ws_id),
                trigger_id=str(trigger_id),
                binding_id=str(binding_id),
                target_type=target_type,
                reason=reason,
            )
        else:
            logger.warning(
                "Skipping extension trigger target; no dispatcher installed",
                sample_outbox_id=sample_outbox_id,
                row_count=row_count,
                workspace_id=str(ws_id),
                trigger_id=str(trigger_id),
                binding_id=str(binding_id),
                target_type=target_type,
                reason=reason,
            )
        record_extension_skip(reason, "dispatch", count=row_count)
    return targets


class TriggerOutboxDispatcher:
    """Dispatch batches of trigger outbox rows. One instance per batch run."""

    def __init__(
        self,
        heartbeat: Callable[[], None] | None = None,
        *,
        agent_slots: asyncio.Semaphore | None = None,
    ) -> None:
        """Set up one batch run.

        Args:
            heartbeat: Called before every start, to show the batch is alive.
            agent_slots: The agent start limit, shared by batches that run at
                once. Defaults to one of ``MAX_CONCURRENT_AGENT_STARTS`` for
                this batch alone.
        """
        self._heartbeat = heartbeat or (lambda: None)
        self._agent_slots = agent_slots or asyncio.Semaphore(
            MAX_CONCURRENT_AGENT_STARTS
        )
        self._org_entitled: dict[tuple[uuid.UUID, Entitlement], bool] = {}
        self._start_deadline = 0.0

    async def dispatch_batch(self, limit: int = BATCH_SIZE) -> BatchResult:
        """Pick, claim, start and finish one batch."""
        return await self.run(await self.claim(limit))

    async def claim(
        self, limit: int = BATCH_SIZE, *, skip: Collection[int] = ()
    ) -> ClaimedBatch:
        """Pick the next ready rows and take their lease. Commits.

        Only this step needs to run one at a time: once it commits, the rows
        are no longer ready, so the next claim picks other rows while this
        batch's starts run.

        Args:
            limit: The most rows to claim.
            skip: Rows that batches still in flight hold. A batch can outlast
                its lease, and its rows must not be claimed again under it.
                The pick is widened by this many rows, so the batch still
                fills with other ready rows.
        """
        async with get_async_session_bypass_rls_context_manager() as session:
            picked = await pick_ready_rows(session, limit + len(skip))
            row_ids = [row_id for row_id in picked if row_id not in skip][:limit]
            rows = await claim_rows(session, row_ids)
        return ClaimedBatch(picked=len(row_ids), rows=tuple(rows))

    async def run(self, batch: ClaimedBatch) -> BatchResult:
        """Start a claimed batch's targets, then finish its rows."""
        rows = batch.rows
        if not rows:
            return BatchResult(batch.picked, 0, 0, 0, 0)
        async with get_async_session_bypass_rls_context_manager() as session:
            context = await self._load_context(session, rows)

        self._start_deadline = time.monotonic() + BATCH_START_DEADLINE_SECONDS
        slots = asyncio.Semaphore(MAX_CONCURRENT_STARTS)
        async with asyncio.TaskGroup() as tasks:
            tasks_by_row = [
                tasks.create_task(self._dispatch_row(row, context, slots))
                for row in rows
            ]
        outcomes = {
            row.id: task.result() for row, task in zip(rows, tasks_by_row, strict=True)
        }

        async with get_async_session_bypass_rls_context_manager() as session:
            summary = await self._finish(session, rows, outcomes)
        failed = sum(o.error is not None for o in outcomes.values())
        deferred = sum(o.deferred for o in outcomes.values())
        delivered = len(rows) - failed - deferred
        _ROWS.add(delivered, {"outcome": "delivered"})
        _ROWS.add(failed - summary.stopped, {"outcome": "retrying"})
        _ROWS.add(summary.stopped, {"outcome": "stopped"})
        _ROWS.add(deferred, {"outcome": "deferred"})
        return BatchResult(
            picked=batch.picked,
            claimed=len(rows),
            delivered=delivered,
            retrying=failed - summary.stopped,
            stopped=summary.stopped,
            deferred=deferred,
            partial=summary.partial,
            undelivered=summary.undelivered,
        )

    async def _load_context(
        self, session: AsyncSession, rows: Sequence[ClaimedRow]
    ) -> BatchContext:
        """Read everything the batch's starts need, once, then let go of the DB."""
        match_errors: dict[int, Exception] = {}
        skipped_outcomes: dict[int, list[BindingOutcome]] = {}
        row_ids = [row.id for row in rows]
        context = BatchContext(
            targets=await _matching_targets(
                session,
                row_ids,
                rows=rows,
                match_errors=match_errors,
                skipped_outcomes=skipped_outcomes,
            ),
            skipped_outcomes=skipped_outcomes,
            match_errors=match_errors,
        )
        kinds_by_workspace: dict[uuid.UUID, set[str]] = {}
        for row in rows:
            if context.targets.get(row.id):
                kinds_by_workspace.setdefault(row.workspace_id, set()).add(row.kind)
        if not kinds_by_workspace:
            return context
        organizations = dict(
            (
                await session.execute(
                    select(Workspace.id, Workspace.organization_id).where(
                        Workspace.id.in_(kinds_by_workspace)
                    )
                )
            )
            .tuples()
            .all()
        )
        for workspace_id, organization_id in organizations.items():
            entitled_kinds = [
                kind
                for kind in sorted(kinds_by_workspace[workspace_id])
                if await self._is_entitled(session, organization_id, kind)
            ]
            if not entitled_kinds:
                continue
            context.entitled.update((workspace_id, kind) for kind in entitled_kinds)
            context.roles[workspace_id] = trigger_service_role(
                workspace_id, organization_id
            )
        live_targets = [
            target
            for row in rows
            if (row.workspace_id, row.kind) in context.entitled
            for target in context.targets.get(row.id, [])
        ]
        workflow_workspaces = {
            row.workspace_id
            for row in rows
            if (row.workspace_id, row.kind) in context.entitled
            and any(
                isinstance(target, WorkflowTarget)
                for target in context.targets.get(row.id, [])
            )
        }
        for workspace_id in workflow_workspaces:
            # Reads the workspace's run settings now, on this session, so the
            # starts later never open a connection for them.
            context.executions[workspace_id] = await WorkflowExecutionsService.connect(
                role=context.roles[workspace_id], session=session
            )
        context.workflows = await published_workflows(
            session,
            {t.workflow_id for t in live_targets if isinstance(t, WorkflowTarget)},
        )
        context.live_presets = await live_presets(
            session,
            {t.agent_preset_id for t in live_targets if isinstance(t, AgentTarget)},
        )
        extension_targets: dict[tuple[uuid.UUID, str], list[ExtensionTarget]] = {}
        for target in live_targets:
            if isinstance(target, ExtensionTarget):
                extension_targets.setdefault(
                    (target.workspace_id, target.target_type), []
                ).append(target)
        dispatchers = load_trigger_extensions().dispatchers
        for (workspace_id, target_type), targets in extension_targets.items():
            role = context.roles[workspace_id]
            try:
                context.prepared[
                    (workspace_id, target_type)
                ] = await _run_workspace_scoped(
                    session,
                    org_id=role.organization_id,
                    workspace_id=workspace_id,
                    fn=lambda d=dispatchers[target_type], ts=targets: d.prepare_batch(
                        session, ts
                    ),
                )
            except Exception as exc:
                context.prepare_errors[(workspace_id, target_type)] = exc
        return context

    async def _is_entitled(
        self, session: AsyncSession, organization_id: uuid.UUID, kind: str
    ) -> bool:
        """Whether the organization has the plan feature of the row's kind."""
        handler = find_outbox_handler(kind)
        if handler is None:
            return False
        if (entitlement := handler.entitlement) is None:
            return True
        key = (organization_id, entitlement)
        if (entitled := self._org_entitled.get(key)) is None:
            entitled = await is_org_entitled(session, organization_id, entitlement)
            self._org_entitled[key] = entitled
        return entitled

    async def _dispatch_row(
        self, row: ClaimedRow, context: BatchContext, slots: asyncio.Semaphore
    ) -> RowOutcome:
        """Start every target of one row and say how it went."""
        if (match_error := context.match_errors.get(row.id)) is not None:
            err = _error_text(match_error)
            if not isinstance(match_error, RETRYABLE_START_ERRORS) and isinstance(
                match_error, PERMANENT_START_ERRORS
            ):
                logger.error(
                    "Dropping trigger event whose handler failed permanently",
                    outbox_id=row.id,
                    workspace_id=str(row.workspace_id),
                    kind=row.kind,
                    error=err,
                )
                return RowOutcome(
                    terminal_drop_reason="permanent_match_error",
                    terminal_drop_error=f"match {row.kind}: {err}"[
                        :LAST_ERROR_MAX_LENGTH
                    ],
                )
            logger.warning(
                "Trigger handler failed to match row; the row will retry",
                outbox_id=row.id,
                workspace_id=str(row.workspace_id),
                kind=row.kind,
                attempt=row.attempts,
                error=err,
            )
            return RowOutcome(error=f"match {row.kind}: {err}"[:LAST_ERROR_MAX_LENGTH])
        skipped = context.skipped_outcomes.get(row.id, ())
        targets = context.targets.get(row.id, [])
        if not targets:
            if find_outbox_handler(row.kind) is None:
                logger.warning(
                    "Dropping trigger event; no handler installed for extension kind",
                    outbox_id=row.id,
                    workspace_id=str(row.workspace_id),
                    trigger_id=str(row.trigger_id)
                    if row.trigger_id is not None
                    else None,
                    kind=row.kind,
                    reason="no_installed_handler",
                )
                record_extension_skip("no_installed_handler", "dispatch")
                return RowOutcome(
                    terminal_drop_reason="no_installed_handler",
                    terminal_drop_error=(
                        f"No handler installed for trigger kind {row.kind!r}"
                    ),
                )
            if skipped:
                return RowOutcome(binding_outcomes=tuple(skipped))
            return RowOutcome()
        if (row.workspace_id, row.kind) not in context.entitled:
            logger.info(
                "Dropping trigger event; the organization lacks the entitlement",
                outbox_id=row.id,
                workspace_id=str(row.workspace_id),
                kind=row.kind,
            )
            return RowOutcome(
                binding_outcomes=(
                    *skipped,
                    *(
                        BindingOutcome(
                            binding_id=target.binding_id,
                            trigger_id=target.trigger_id,
                            target_type=target_type_name(target),
                            status=BindingOutcomeStatus.DROPPED,
                            error=ENTITLEMENT_MISSING_ERROR,
                        )
                        for target in targets
                    ),
                ),
                terminal_drop_reason="entitlement_missing",
                terminal_drop_error=ENTITLEMENT_MISSING_ERROR,
            )
        results = await asyncio.gather(
            *(self._start(row, target, context, slots) for target in targets),
            return_exceptions=True,
        )
        errors: list[str] = []
        deferred = False
        binding_outcomes: list[BindingOutcome] = list(skipped)
        for target, result in zip(targets, results, strict=True):
            target_type = target_type_name(target)
            if isinstance(result, StartDeferred):
                deferred = True
                record_trigger_start(target_type, "deferred")
                binding_outcomes.append(
                    BindingOutcome(
                        binding_id=target.binding_id,
                        trigger_id=target.trigger_id,
                        target_type=target_type,
                        status=BindingOutcomeStatus.RETRYABLE_FAILED,
                        error=FINAL_ATTEMPT_DEADLINE_ERROR,
                    )
                )
            elif isinstance(result, BaseException):
                if not isinstance(result, Exception):
                    raise result
                record_trigger_start(target_type, "failed")
                err = _error_text(result)
                logger.warning(
                    "Trigger target failed to start; the row will retry",
                    outbox_id=row.id,
                    binding_id=str(target.binding_id),
                    attempt=row.attempts,
                    error=err,
                )
                errors.append(f"binding {target.binding_id}: {err}")
                binding_outcomes.append(
                    BindingOutcome(
                        binding_id=target.binding_id,
                        trigger_id=target.trigger_id,
                        target_type=target_type,
                        status=BindingOutcomeStatus.RETRYABLE_FAILED,
                        error=err[:LAST_ERROR_MAX_LENGTH],
                    )
                )
            else:
                record_trigger_start(target_type, result.outcome)
                if result.outcome == "dropped":
                    binding_outcomes.append(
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
                    binding_outcomes.append(
                        BindingOutcome(
                            binding_id=target.binding_id,
                            trigger_id=target.trigger_id,
                            target_type=target_type,
                            status=BindingOutcomeStatus.STARTED,
                        )
                    )
        if errors:
            return RowOutcome(
                error="; ".join(errors)[:LAST_ERROR_MAX_LENGTH],
                binding_outcomes=tuple(binding_outcomes),
            )
        return RowOutcome(
            deferred=deferred,
            binding_outcomes=tuple(binding_outcomes),
        )

    async def _start(
        self,
        row: ClaimedRow,
        target: Target,
        context: BatchContext,
        slots: asyncio.Semaphore,
    ) -> StartAttempt:
        # The agent limit is taken before the start's timeout begins, so
        # waiting for it never times a start out.
        agent_slot = (
            self._agent_slots
            if isinstance(target, AgentTarget)
            else contextlib.nullcontext()
        )
        async with slots, agent_slot:
            if time.monotonic() >= self._start_deadline:
                raise StartDeferred
            self._heartbeat()
            role = context.roles[row.workspace_id]
            log = logger.bind(
                outbox_id=row.id,
                binding_id=str(target.binding_id),
                workspace_id=str(row.workspace_id),
            )
            try:
                async with asyncio.timeout(START_TIMEOUT_SECONDS):
                    match target:
                        case WorkflowTarget():
                            return await self._start_workflow(row, target, context)
                        case AgentTarget():
                            return await self._start_agent(row, target, role, context)
                        case ExtensionTarget():
                            key = (target.workspace_id, target.target_type)
                            if (
                                prepare_error := context.prepare_errors.get(key)
                            ) is not None:
                                raise prepare_error
                            dispatcher = load_trigger_extensions().dispatchers[
                                target.target_type
                            ]
                            outcome = await dispatcher.dispatch(
                                row=row,
                                target=target,
                                role=role,
                                trigger_chain=extend_trigger_chain(
                                    row.chain, target.trigger_id
                                ),
                                prepared=context.prepared.get(key),
                            )
                            if outcome == "dropped":
                                return StartAttempt(
                                    "dropped",
                                    f"Extension target dispatcher {target.target_type!r} dropped the event",
                                )
                            return StartAttempt(outcome)
            except RETRYABLE_START_ERRORS:
                raise
            except PERMANENT_START_ERRORS as e:
                err = _error_text(e)
                log.error(
                    "Dropping trigger target that cannot start",
                    error=err,
                )
                return StartAttempt("dropped", err)

    async def _start_workflow(
        self, row: ClaimedRow, target: WorkflowTarget, context: BatchContext
    ) -> StartAttempt:
        published = context.workflows.get(target.workflow_id)
        if published is None:
            logger.warning(
                "Dropping trigger run; the workflow has no valid published definition",
                outbox_id=row.id,
                binding_id=str(target.binding_id),
                workflow_id=str(target.workflow_id),
            )
            return StartAttempt("dropped", "Workflow has no valid published definition")
        handler = self._handler(row)
        outcome = await start_workflow_target(
            context.executions[row.workspace_id],
            target=target,
            published=published,
            wf_exec_id=trigger_exec_id(
                target.binding_id, row.occurrence_key, target.workflow_id
            ),
            payload=handler.workflow_payload(row.payload, published),
            trigger_type=handler.trigger_type,
            trigger_chain=extend_trigger_chain(row.chain, target.trigger_id),
        )
        return StartAttempt(outcome)

    async def _start_agent(
        self,
        row: ClaimedRow,
        target: AgentTarget,
        role: Role,
        context: BatchContext,
    ) -> StartAttempt:
        if target.agent_preset_id not in context.live_presets:
            logger.warning(
                "Dropping trigger run; the agent preset was deleted",
                outbox_id=row.id,
                binding_id=str(target.binding_id),
                agent_preset_id=str(target.agent_preset_id),
            )
            return StartAttempt("dropped", "Agent preset was deleted")
        handler = self._handler(row)
        if handler.agent_event_notice is None:
            raise ValueError(f"Trigger kind {row.kind} has no agent event notice")
        message = build_agent_message(
            target.instruction,
            handler.agent_event(row.payload),
            handler.agent_event_notice,
        )
        # The instruction is the workspace's own text; it still must not pass
        # for a channel message's envelope.
        refuse_channel_envelope(message)
        async with AgentSessionService.with_session(role=role) as service:
            outcome = await start_agent_target(
                service,
                target=target,
                occurrence_key=row.occurrence_key,
                message=message,
                trigger_chain=extend_trigger_chain(row.chain, target.trigger_id),
            )
        return StartAttempt(outcome)

    @staticmethod
    def _handler(row: ClaimedRow) -> OutboxHandler:
        """The handler of a row that matched targets, so has one."""
        if (handler := find_outbox_handler(row.kind)) is None:
            raise ValueError(f"No handler for trigger kind {row.kind}")
        return handler

    async def _finish(
        self,
        session: AsyncSession,
        rows: Sequence[ClaimedRow],
        outcomes: dict[int, RowOutcome],
    ) -> _FinishSummary:
        """Delete delivered rows, release deferred ones, schedule or stop the rest,
        and persist drop-only outcomes for terminal rows in the same transaction.

        A row is deleted or updated only while it still carries this batch's
        lease, so a slow batch whose lease ran out never overrides a newer
        attempt, which may have matched a binding added since. The newer
        attempt finds this batch's runs already started and finishes the row.
        """
        delivered = [
            (row.id, row.lease_until)
            for row in rows
            if outcomes[row.id].error is None and not outcomes[row.id].deferred
        ]
        fenced_deleted: set[int] = set()
        if delivered:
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
                        # The batch holds no ORM objects to keep in sync.
                        .execution_options(synchronize_session=False)
                    )
                ).all()
            )
        fenced_stopped: set[int] = set()
        for row in rows:
            this_attempt = and_(
                EventOutbox.id == row.id, EventOutbox.next_attempt_at == row.lease_until
            )
            outcome = outcomes[row.id]
            if outcome.deferred and outcome.error is None:
                # None of its deferred targets began; give the attempt back.
                await session.execute(
                    update(EventOutbox)
                    .where(this_attempt)
                    .values(
                        attempts=EventOutbox.attempts - 1, next_attempt_at=func.now()
                    )
                )
                continue
            if (error := outcome.error) is None:
                continue
            stop = row.attempts >= MAX_ATTEMPTS
            stmt = (
                update(EventOutbox)
                .where(this_attempt)
                .values(
                    last_error=error,
                    next_attempt_at=None
                    if stop
                    else func.now() + retry_delay(row.attempts),
                )
            )
            if stop:
                if (await session.scalar(stmt.returning(EventOutbox.id))) is not None:
                    fenced_stopped.add(row.id)
            else:
                await session.execute(stmt)

        finalizations = [
            build_row_finalization(
                row,
                outcomes[row.id],
                is_stopped=row.id in fenced_stopped,
            )
            for row in rows
            if row.id in fenced_deleted or row.id in fenced_stopped
        ]
        if finalizations:
            await persist_finalizations(session, finalizations)
        await session.commit()

        partial, undelivered = report_finalizations(finalizations)
        return _FinishSummary(
            stopped=len(fenced_stopped),
            partial=partial,
            undelivered=undelivered,
        )
