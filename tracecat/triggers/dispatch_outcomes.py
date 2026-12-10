"""Per-binding dispatch outcome classification, transition planning, and persistence.

Shared by both ``TriggerOutboxDispatcher._finish`` and ``claim_rows`` lease-expiry
handling so DB writes, row delivery status (``delivered`` / ``partial`` /
``undelivered``), and terminal-drop alerts always follow one transition plan.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TypedDict

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.db.models import TriggerDispatchOutcome
from tracecat.triggers.dispatch_types import (
    AgentTarget,
    BindingOutcome,
    BindingOutcomeStatus,
    ClaimedRow,
    ExtensionTarget,
    RowDeliveryStatus,
    RowOutcome,
    Target,
    TerminalDropReason,
    WorkflowTarget,
)
from tracecat.triggers.enums import TriggerTargetType

OUTCOME_UPSERT_CHUNK_SIZE = 500
TERMINAL_BINDING_STATUSES = frozenset(
    {BindingOutcomeStatus.STARTED, BindingOutcomeStatus.DROPPED}
)
REMOVED_BINDING_ERROR = "Binding was disabled or removed before retry"
DEFERRED_DEADLINE_ERROR = "Deferred: batch start deadline passed"
FINAL_ATTEMPT_DEADLINE_ERROR = "Batch start deadline passed on final attempt"
ENTITLEMENT_MISSING_ERROR = "Organization lacks the required entitlement"
NO_ONLINE_BINDINGS_ERROR = "No matching online bindings or trigger is offline"
ROW_LEVEL_TARGET_TYPE = "none"
_MAX_SENSITIVE_PAYLOAD_VALUES = 64


class OutcomeRowValues(TypedDict):
    """Column payload for one ``trigger_dispatch_outcome`` upsert row."""

    workspace_id: uuid.UUID
    outbox_id: int
    trigger_id: uuid.UUID | None
    binding_id: uuid.UUID | None
    occurrence_key: str
    kind: str
    target_type: str
    status: str
    attempts: int
    last_error: str | None


@dataclass(frozen=True, slots=True)
class RowFinalization:
    """Single source of truth for one fenced row's DB writes, status, and alert."""

    row: ClaimedRow
    upsert_rows: tuple[OutcomeRowValues, ...]
    promote_retryable: bool
    promote_retryable_error: str | None
    is_terminal: bool
    delivery_status: RowDeliveryStatus
    alert_reason: TerminalDropReason | None
    alert_dropped_ids: tuple[uuid.UUID, ...]
    alert_started_ids: tuple[uuid.UUID, ...]
    alert_error: str | None


def target_type_name(target: Target) -> str:
    """Return the string ``target_type`` for any built-in or extension target."""
    match target:
        case WorkflowTarget():
            return TriggerTargetType.WORKFLOW
        case AgentTarget():
            return TriggerTargetType.AGENT
        case ExtensionTarget(target_type=target_type):
            return target_type


def payload_sensitive_values(payload: dict[str, object]) -> tuple[str, ...]:
    """Top-level string values from an event payload for error-text redaction."""
    values: list[str] = []
    for value in payload.values():
        if isinstance(value, str) and len(value) >= 4:
            values.append(value)
            if len(values) >= _MAX_SENSITIVE_PAYLOAD_VALUES:
                break
    return tuple(values)


def classify_row_delivery_status(
    statuses: Sequence[BindingOutcomeStatus],
) -> RowDeliveryStatus:
    """Classify a terminal outbox row from its per-binding statuses.

    - ``delivered``: all matched bindings started (or no bindings matched).
    - ``partial``: at least one binding started and at least one failed/dropped.
    - ``undelivered``: no bindings started and at least one failed/dropped.
    """
    if not statuses:
        return RowDeliveryStatus.DELIVERED
    started = sum(status is BindingOutcomeStatus.STARTED for status in statuses)
    if started == len(statuses):
        return RowDeliveryStatus.DELIVERED
    if started > 0:
        return RowDeliveryStatus.PARTIAL
    return RowDeliveryStatus.UNDELIVERED


def build_row_finalization(
    row: ClaimedRow,
    outcome: RowOutcome,
    prior: dict[uuid.UUID, BindingOutcomeStatus],
    *,
    is_deleted: bool,
    is_stopped: bool,
) -> RowFinalization:
    """Compute one fenced row's persistence writes, delivery status, and alert."""
    combined: dict[uuid.UUID, BindingOutcomeStatus] = dict(prior)
    upsert_rows: list[OutcomeRowValues] = []
    newly_dropped_ids: list[uuid.UUID] = []
    newly_dropped_errors: list[str] = []

    for bo in outcome.binding_outcomes:
        final_status = (
            BindingOutcomeStatus.DROPPED
            if is_stopped and bo.status is BindingOutcomeStatus.RETRYABLE_FAILED
            else bo.status
        )
        upsert_rows.append(
            OutcomeRowValues(
                workspace_id=row.workspace_id,
                outbox_id=row.id,
                trigger_id=bo.trigger_id,
                binding_id=bo.binding_id,
                occurrence_key=row.occurrence_key,
                kind=row.kind,
                target_type=bo.target_type,
                status=final_status.value,
                attempts=1,
                last_error=bo.error,
            )
        )
        if combined.get(bo.binding_id) not in TERMINAL_BINDING_STATUSES:
            combined[bo.binding_id] = final_status
            if final_status is BindingOutcomeStatus.DROPPED:
                newly_dropped_ids.append(bo.binding_id)
                if bo.error is not None:
                    newly_dropped_errors.append(f"binding {bo.binding_id}: {bo.error}")

    # Persist deferred targets even on non-stopped rows so that if a deferred
    # binding is later disabled/removed or the final attempt loses its lease,
    # its identity is still accounted for and alerted on terminal drop.
    deferred_status = (
        BindingOutcomeStatus.DROPPED
        if is_stopped
        else BindingOutcomeStatus.RETRYABLE_FAILED
    )
    deferred_error = (
        FINAL_ATTEMPT_DEADLINE_ERROR if is_stopped else DEFERRED_DEADLINE_ERROR
    )
    for target in outcome.deferred_targets:
        upsert_rows.append(
            OutcomeRowValues(
                workspace_id=row.workspace_id,
                outbox_id=row.id,
                trigger_id=target.trigger_id,
                binding_id=target.binding_id,
                occurrence_key=row.occurrence_key,
                kind=row.kind,
                target_type=target_type_name(target),
                status=deferred_status.value,
                attempts=1,
                last_error=deferred_error,
            )
        )
        if combined.get(target.binding_id) not in TERMINAL_BINDING_STATUSES:
            combined[target.binding_id] = deferred_status
            if deferred_status is BindingOutcomeStatus.DROPPED:
                newly_dropped_ids.append(target.binding_id)
                newly_dropped_errors.append(
                    f"binding {target.binding_id}: {deferred_error}"
                )

    promote_retryable = False
    promote_retryable_error: str | None = None
    if is_deleted or is_stopped:
        leftover_failed = [
            bid
            for bid, status in combined.items()
            if status is BindingOutcomeStatus.RETRYABLE_FAILED
        ]
        if leftover_failed:
            promote_retryable = True
            if is_deleted:
                promote_retryable_error = (
                    outcome.terminal_drop_error or REMOVED_BINDING_ERROR
                )
            for bid in leftover_failed:
                combined[bid] = BindingOutcomeStatus.DROPPED
                newly_dropped_ids.append(bid)
                if promote_retryable_error is not None:
                    newly_dropped_errors.append(
                        f"binding {bid}: {promote_retryable_error}"
                    )

    started_ids = tuple(
        bid
        for bid, status in combined.items()
        if status is BindingOutcomeStatus.STARTED
    )
    all_dropped_ids = tuple(
        bid
        for bid, status in combined.items()
        if status is BindingOutcomeStatus.DROPPED
    )

    alert_reason: TerminalDropReason | None = None
    alert_dropped_ids: tuple[uuid.UUID, ...] = ()
    alert_error: str | None = None

    if is_deleted:
        is_terminal = True
        if outcome.terminal_drop_reason is not None:
            delivery_status = (
                RowDeliveryStatus.PARTIAL
                if started_ids
                else RowDeliveryStatus.UNDELIVERED
            )
            alert_reason = outcome.terminal_drop_reason
            alert_dropped_ids = all_dropped_ids
            alert_error = outcome.terminal_drop_error
            if not all_dropped_ids:
                upsert_rows.append(
                    OutcomeRowValues(
                        workspace_id=row.workspace_id,
                        outbox_id=row.id,
                        trigger_id=row.trigger_id,
                        binding_id=None,
                        occurrence_key=row.occurrence_key,
                        kind=row.kind,
                        target_type=ROW_LEVEL_TARGET_TYPE,
                        status=BindingOutcomeStatus.DROPPED.value,
                        attempts=max(row.attempts, 1),
                        last_error=outcome.terminal_drop_error,
                    )
                )
        else:
            delivery_status = classify_row_delivery_status(list(combined.values()))
            if newly_dropped_ids:
                alert_reason = "permanent_drop"
                alert_dropped_ids = tuple(newly_dropped_ids)
                alert_error = (
                    "; ".join(newly_dropped_errors) if newly_dropped_errors else None
                )
    elif is_stopped:
        is_terminal = True
        delivery_status = (
            classify_row_delivery_status(list(combined.values()))
            if combined
            else RowDeliveryStatus.UNDELIVERED
        )
        alert_reason = "attempt_cap_reached"
        alert_dropped_ids = all_dropped_ids
        alert_error = outcome.error
        if not all_dropped_ids:
            upsert_rows.append(
                OutcomeRowValues(
                    workspace_id=row.workspace_id,
                    outbox_id=row.id,
                    trigger_id=row.trigger_id,
                    binding_id=None,
                    occurrence_key=row.occurrence_key,
                    kind=row.kind,
                    target_type=ROW_LEVEL_TARGET_TYPE,
                    status=BindingOutcomeStatus.DROPPED.value,
                    attempts=max(row.attempts, 1),
                    last_error=outcome.error,
                )
            )
    else:
        is_terminal = False
        delivery_status = classify_row_delivery_status(list(combined.values()))
        if newly_dropped_ids:
            alert_reason = "permanent_drop"
            alert_dropped_ids = tuple(newly_dropped_ids)
            alert_error = (
                "; ".join(newly_dropped_errors) if newly_dropped_errors else None
            )

    return RowFinalization(
        row=row,
        upsert_rows=tuple(upsert_rows),
        promote_retryable=promote_retryable,
        promote_retryable_error=promote_retryable_error,
        is_terminal=is_terminal,
        delivery_status=delivery_status,
        alert_reason=alert_reason,
        alert_dropped_ids=alert_dropped_ids,
        alert_started_ids=started_ids,
        alert_error=alert_error,
    )


def build_lease_expired_finalization(
    row: ClaimedRow,
    prior: dict[uuid.UUID, BindingOutcomeStatus],
    *,
    matched_targets: Sequence[Target],
    skipped_outcomes: Sequence[BindingOutcome],
    last_error: str | None,
    lease_expired_error: str,
    max_error_length: int,
) -> RowFinalization:
    """Compute finalization for a row stopped in ``claim_rows`` after lease expiry."""
    combined: dict[uuid.UUID, BindingOutcomeStatus] = dict(prior)
    upsert_rows: list[OutcomeRowValues] = []
    fallback_error = (last_error or lease_expired_error)[:max_error_length]

    promote_retryable = False
    for bid, status in list(combined.items()):
        if status is BindingOutcomeStatus.RETRYABLE_FAILED:
            promote_retryable = True
            combined[bid] = BindingOutcomeStatus.DROPPED

    for target in matched_targets:
        if target.binding_id in combined:
            continue
        combined[target.binding_id] = BindingOutcomeStatus.DROPPED
        upsert_rows.append(
            OutcomeRowValues(
                workspace_id=row.workspace_id,
                outbox_id=row.id,
                trigger_id=target.trigger_id,
                binding_id=target.binding_id,
                occurrence_key=row.occurrence_key,
                kind=row.kind,
                target_type=target_type_name(target),
                status=BindingOutcomeStatus.DROPPED.value,
                attempts=1,
                last_error=fallback_error,
            )
        )

    for bo in skipped_outcomes:
        if bo.binding_id in combined:
            continue
        combined[bo.binding_id] = BindingOutcomeStatus.DROPPED
        upsert_rows.append(
            OutcomeRowValues(
                workspace_id=row.workspace_id,
                outbox_id=row.id,
                trigger_id=bo.trigger_id,
                binding_id=bo.binding_id,
                occurrence_key=row.occurrence_key,
                kind=row.kind,
                target_type=bo.target_type,
                status=BindingOutcomeStatus.DROPPED.value,
                attempts=1,
                last_error=(bo.error or fallback_error)[:max_error_length],
            )
        )

    started_ids = tuple(
        bid
        for bid, status in combined.items()
        if status is BindingOutcomeStatus.STARTED
    )
    dropped_ids = tuple(
        bid
        for bid, status in combined.items()
        if status is BindingOutcomeStatus.DROPPED
    )
    if not dropped_ids:
        upsert_rows.append(
            OutcomeRowValues(
                workspace_id=row.workspace_id,
                outbox_id=row.id,
                trigger_id=row.trigger_id,
                binding_id=None,
                occurrence_key=row.occurrence_key,
                kind=row.kind,
                target_type=ROW_LEVEL_TARGET_TYPE,
                status=BindingOutcomeStatus.DROPPED.value,
                attempts=max(row.attempts, 1),
                last_error=fallback_error,
            )
        )
    # A row stopped by final-attempt lease expiry never finished delivering all
    # bindings, so it is partial if any binding started, else undelivered.
    delivery_status = (
        RowDeliveryStatus.PARTIAL if started_ids else RowDeliveryStatus.UNDELIVERED
    )
    return RowFinalization(
        row=row,
        upsert_rows=tuple(upsert_rows),
        promote_retryable=promote_retryable,
        promote_retryable_error=lease_expired_error if promote_retryable else None,
        is_terminal=True,
        delivery_status=delivery_status,
        alert_reason="lease_expired_at_cap",
        alert_dropped_ids=dropped_ids,
        alert_started_ids=started_ids,
        alert_error=last_error,
    )


async def load_prior_outcomes(
    session: AsyncSession, outbox_ids: Sequence[int]
) -> dict[int, dict[uuid.UUID, BindingOutcomeStatus]]:
    """Read already-recorded per-binding statuses for a batch of outbox rows."""
    if not outbox_ids:
        return {}
    rows = await session.execute(
        select(
            TriggerDispatchOutcome.outbox_id,
            TriggerDispatchOutcome.binding_id,
            TriggerDispatchOutcome.status,
        ).where(
            TriggerDispatchOutcome.outbox_id.in_(outbox_ids),
            TriggerDispatchOutcome.binding_id.is_not(None),
        )
    )
    prior: dict[int, dict[uuid.UUID, BindingOutcomeStatus]] = {}
    for outbox_id, binding_id, status in rows.tuples():
        if binding_id is not None:
            prior.setdefault(outbox_id, {})[binding_id] = BindingOutcomeStatus(status)
    return prior


async def upsert_binding_outcomes(
    session: AsyncSession, values: Sequence[OutcomeRowValues]
) -> None:
    """Upsert per-binding and row-level outcomes monotonically inside one tx."""
    if not values:
        return
    # Deduplicate by key so ON CONFLICT DO UPDATE never sees a key twice in one
    # statement; split per-binding rows from row-level (binding_id IS NULL) rows.
    deduped_bindings: dict[tuple[int, uuid.UUID], OutcomeRowValues] = {}
    deduped_row_level: dict[int, OutcomeRowValues] = {}
    for item in values:
        binding_id = item["binding_id"]
        if binding_id is not None:
            deduped_bindings[(item["outbox_id"], binding_id)] = item
        else:
            deduped_row_level[item["outbox_id"]] = item

    binding_list = list(deduped_bindings.values())
    for start in range(0, len(binding_list), OUTCOME_UPSERT_CHUNK_SIZE):
        chunk = binding_list[start : start + OUTCOME_UPSERT_CHUNK_SIZE]
        stmt = pg_insert(TriggerDispatchOutcome).values(chunk)
        stmt = stmt.on_conflict_do_update(
            index_elements=[
                TriggerDispatchOutcome.outbox_id,
                TriggerDispatchOutcome.binding_id,
            ],
            index_where=TriggerDispatchOutcome.binding_id.is_not(None),
            set_={
                "status": stmt.excluded.status,
                "attempts": TriggerDispatchOutcome.attempts + 1,
                "last_error": stmt.excluded.last_error,
                "updated_at": func.now(),
            },
            where=TriggerDispatchOutcome.status
            == BindingOutcomeStatus.RETRYABLE_FAILED.value,
        )
        await session.execute(stmt)

    row_level_list = list(deduped_row_level.values())
    for start in range(0, len(row_level_list), OUTCOME_UPSERT_CHUNK_SIZE):
        chunk = row_level_list[start : start + OUTCOME_UPSERT_CHUNK_SIZE]
        stmt = pg_insert(TriggerDispatchOutcome).values(chunk)
        stmt = stmt.on_conflict_do_nothing(
            index_elements=[TriggerDispatchOutcome.outbox_id],
            index_where=TriggerDispatchOutcome.binding_id.is_(None),
        )
        await session.execute(stmt)


async def mark_retryable_outcomes_dropped(
    session: AsyncSession,
    outbox_ids: Sequence[int],
    *,
    fallback_error: str | None = None,
) -> None:
    """Promote remaining retryable_failed outcomes to dropped on terminal stop."""
    if not outbox_ids:
        return
    values: dict[str, object] = {
        "status": BindingOutcomeStatus.DROPPED.value,
        "updated_at": func.now(),
    }
    if fallback_error is not None:
        values["last_error"] = func.coalesce(
            TriggerDispatchOutcome.last_error, fallback_error
        )
    await session.execute(
        update(TriggerDispatchOutcome)
        .where(
            TriggerDispatchOutcome.outbox_id.in_(outbox_ids),
            TriggerDispatchOutcome.status
            == BindingOutcomeStatus.RETRYABLE_FAILED.value,
        )
        .values(**values)
    )


async def persist_finalizations(
    session: AsyncSession, finalizations: Sequence[RowFinalization]
) -> None:
    """Persist all upserts and retryable->dropped promotions inside one tx."""
    upsert_rows: list[OutcomeRowValues] = [
        item for fin in finalizations for item in fin.upsert_rows
    ]
    await upsert_binding_outcomes(session, upsert_rows)
    promote_by_error: dict[str | None, list[int]] = {}
    for fin in finalizations:
        if fin.promote_retryable:
            promote_by_error.setdefault(fin.promote_retryable_error, []).append(
                fin.row.id
            )
    for fallback_error, outbox_ids in promote_by_error.items():
        await mark_retryable_outcomes_dropped(
            session, outbox_ids, fallback_error=fallback_error
        )
