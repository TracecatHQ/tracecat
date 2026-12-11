"""Drop-only trigger dispatch outcome classification, planning, and persistence.

Shared by ``TriggerOutboxDispatcher._finish``, ``claim_rows`` lease-expiry
handling, and ``tracecat/webhooks/targets.py::_finish`` so DB drop writes,
row delivery classification (``delivered`` / ``partial`` / ``undelivered``),
and terminal-drop owner alerts always follow one plan.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TypedDict

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.db.models import TriggerDispatchOutcome
from tracecat.triggers.dispatch_types import (
    AgentTarget,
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

OUTCOME_INSERT_CHUNK_SIZE = 500
FINAL_ATTEMPT_DEADLINE_ERROR = "Batch start deadline passed on final attempt"
ENTITLEMENT_MISSING_ERROR = "Organization lacks the required entitlement"
ROW_LEVEL_TARGET_TYPE = "none"


class OutcomeRowValues(TypedDict):
    """Column payload for one drop-only ``trigger_dispatch_outcome`` row."""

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
    """Single source of truth for one terminal row's drop writes, status, and alert."""

    outbox_id: int
    workspace_id: uuid.UUID
    kind: str
    trigger_id: uuid.UUID | None
    occurrence_key: str
    attempts: int
    drop_rows: tuple[OutcomeRowValues, ...]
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


def _drop_row(
    *,
    workspace_id: uuid.UUID,
    outbox_id: int,
    trigger_id: uuid.UUID | None,
    binding_id: uuid.UUID | None,
    occurrence_key: str,
    kind: str,
    target_type: str,
    attempts: int,
    last_error: str | None,
) -> OutcomeRowValues:
    """Build one drop-only ``trigger_dispatch_outcome`` insert payload."""
    return OutcomeRowValues(
        workspace_id=workspace_id,
        outbox_id=outbox_id,
        trigger_id=trigger_id,
        binding_id=binding_id,
        occurrence_key=occurrence_key,
        kind=kind,
        target_type=target_type,
        status=BindingOutcomeStatus.DROPPED.value,
        attempts=max(attempts, 1),
        last_error=last_error,
    )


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
    *,
    is_stopped: bool,
) -> RowFinalization:
    """Compute drop writes, delivery status, and alert for one terminal row."""
    statuses: list[BindingOutcomeStatus] = []
    drop_rows: list[OutcomeRowValues] = []
    started_ids: list[uuid.UUID] = []
    dropped_ids: list[uuid.UUID] = []
    dropped_errors: list[str] = []

    for bo in outcome.binding_outcomes:
        final_status = (
            BindingOutcomeStatus.DROPPED
            if is_stopped and bo.status is BindingOutcomeStatus.RETRYABLE_FAILED
            else bo.status
        )
        statuses.append(final_status)
        if final_status is BindingOutcomeStatus.STARTED:
            started_ids.append(bo.binding_id)
        elif final_status is BindingOutcomeStatus.DROPPED:
            dropped_ids.append(bo.binding_id)
            if bo.error is not None:
                dropped_errors.append(f"binding {bo.binding_id}: {bo.error}")
            drop_rows.append(
                _drop_row(
                    workspace_id=row.workspace_id,
                    outbox_id=row.id,
                    trigger_id=bo.trigger_id,
                    binding_id=bo.binding_id,
                    occurrence_key=row.occurrence_key,
                    kind=row.kind,
                    target_type=bo.target_type,
                    attempts=row.attempts,
                    last_error=bo.error,
                )
            )

    alert_reason: TerminalDropReason | None = None
    alert_error: str | None = None

    if is_stopped:
        delivery_status = (
            classify_row_delivery_status(statuses)
            if statuses
            else RowDeliveryStatus.UNDELIVERED
        )
        alert_reason = outcome.terminal_drop_reason or "attempt_cap_reached"
        alert_error = outcome.error
        if not dropped_ids:
            drop_rows.append(
                _drop_row(
                    workspace_id=row.workspace_id,
                    outbox_id=row.id,
                    trigger_id=row.trigger_id,
                    binding_id=None,
                    occurrence_key=row.occurrence_key,
                    kind=row.kind,
                    target_type=ROW_LEVEL_TARGET_TYPE,
                    attempts=row.attempts,
                    last_error=outcome.terminal_drop_error or outcome.error,
                )
            )
    elif outcome.terminal_drop_reason is not None:
        delivery_status = (
            RowDeliveryStatus.PARTIAL if started_ids else RowDeliveryStatus.UNDELIVERED
        )
        alert_reason = outcome.terminal_drop_reason
        alert_error = outcome.terminal_drop_error
        if not dropped_ids:
            drop_rows.append(
                _drop_row(
                    workspace_id=row.workspace_id,
                    outbox_id=row.id,
                    trigger_id=row.trigger_id,
                    binding_id=None,
                    occurrence_key=row.occurrence_key,
                    kind=row.kind,
                    target_type=ROW_LEVEL_TARGET_TYPE,
                    attempts=row.attempts,
                    last_error=outcome.terminal_drop_error,
                )
            )
    else:
        delivery_status = classify_row_delivery_status(statuses)
        if dropped_ids:
            alert_reason = "permanent_drop"
            alert_error = "; ".join(dropped_errors) if dropped_errors else None

    return RowFinalization(
        outbox_id=row.id,
        workspace_id=row.workspace_id,
        kind=row.kind,
        trigger_id=row.trigger_id,
        occurrence_key=row.occurrence_key,
        attempts=row.attempts,
        drop_rows=tuple(drop_rows),
        delivery_status=delivery_status,
        alert_reason=alert_reason,
        alert_dropped_ids=tuple(dropped_ids),
        alert_started_ids=tuple(started_ids),
        alert_error=alert_error,
    )


def build_lease_expired_finalization(
    *,
    outbox_id: int,
    workspace_id: uuid.UUID,
    kind: str,
    trigger_id: uuid.UUID | None,
    occurrence_key: str,
    attempts: int,
    last_error: str | None,
) -> RowFinalization:
    """Build a row-level dropped finalization for a lease-expired cap stop."""
    return RowFinalization(
        outbox_id=outbox_id,
        workspace_id=workspace_id,
        kind=kind,
        trigger_id=trigger_id,
        occurrence_key=occurrence_key,
        attempts=attempts,
        drop_rows=(
            _drop_row(
                workspace_id=workspace_id,
                outbox_id=outbox_id,
                trigger_id=trigger_id,
                binding_id=None,
                occurrence_key=occurrence_key,
                kind=kind,
                target_type=ROW_LEVEL_TARGET_TYPE,
                attempts=attempts,
                last_error=last_error,
            ),
        ),
        delivery_status=RowDeliveryStatus.UNDELIVERED,
        alert_reason="lease_expired_at_cap",
        alert_dropped_ids=(),
        alert_started_ids=(),
        alert_error=last_error,
    )


async def persist_finalizations(
    session: AsyncSession, finalizations: Sequence[RowFinalization]
) -> None:
    """Insert drop-only outcome rows via ``ON CONFLICT DO NOTHING`` inside one tx."""
    deduped_bindings: dict[tuple[int, uuid.UUID], OutcomeRowValues] = {}
    deduped_row_level: dict[int, OutcomeRowValues] = {}
    for fin in finalizations:
        for item in fin.drop_rows:
            binding_id = item["binding_id"]
            if binding_id is not None:
                deduped_bindings[(item["outbox_id"], binding_id)] = item
            else:
                deduped_row_level[item["outbox_id"]] = item

    binding_list = list(deduped_bindings.values())
    for start in range(0, len(binding_list), OUTCOME_INSERT_CHUNK_SIZE):
        chunk = binding_list[start : start + OUTCOME_INSERT_CHUNK_SIZE]
        stmt = (
            pg_insert(TriggerDispatchOutcome)
            .values(chunk)
            .on_conflict_do_nothing(
                index_elements=[
                    TriggerDispatchOutcome.outbox_id,
                    TriggerDispatchOutcome.binding_id,
                ],
                index_where=TriggerDispatchOutcome.binding_id.is_not(None),
            )
        )
        await session.execute(stmt)

    row_level_list = list(deduped_row_level.values())
    for start in range(0, len(row_level_list), OUTCOME_INSERT_CHUNK_SIZE):
        chunk = row_level_list[start : start + OUTCOME_INSERT_CHUNK_SIZE]
        stmt = (
            pg_insert(TriggerDispatchOutcome)
            .values(chunk)
            .on_conflict_do_nothing(
                index_elements=[TriggerDispatchOutcome.outbox_id],
                index_where=TriggerDispatchOutcome.binding_id.is_(None),
            )
        )
        await session.execute(stmt)
