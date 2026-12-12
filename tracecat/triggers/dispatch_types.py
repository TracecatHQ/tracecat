"""Domain types of the trigger event dispatcher (``tracecat.triggers.dispatch``)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from tracecat.dsl.common import DSLInput
from tracecat.registry.lock.types import RegistryLock

type StartOutcome = Literal["started", "already_started", "dropped"]
type TerminalDropReason = Literal[
    "permanent_drop",
    "attempt_cap_reached",
    "lease_expired_at_cap",
    "permanent_match_error",
    "no_installed_handler",
    "entitlement_missing",
]


@dataclass(frozen=True, slots=True)
class StartAttempt:
    """Outcome of starting one binding, carrying a redacted reason on drop."""

    outcome: StartOutcome
    error: str | None = None


class BindingOutcomeStatus(StrEnum):
    """Per-binding start status used to classify one dispatch attempt."""

    STARTED = "started"
    RETRYABLE_FAILED = "retryable_failed"
    DROPPED = "dropped"


class RowDeliveryStatus(StrEnum):
    """Overall delivery outcome of a finished or stopped outbox row."""

    DELIVERED = "delivered"
    PARTIAL = "partial"
    UNDELIVERED = "undelivered"


@dataclass(frozen=True, slots=True)
class BindingOutcome:
    """Outcome of attempting one binding for an outbox row."""

    binding_id: uuid.UUID
    trigger_id: uuid.UUID
    target_type: str
    status: BindingOutcomeStatus
    error: str | None = None


@dataclass(frozen=True, slots=True)
class RowOutcome:
    """How one row's starts went: all landed, some failed, or none began."""

    error: str | None = None
    deferred: bool = False
    binding_outcomes: tuple[BindingOutcome, ...] = ()
    terminal_drop_reason: TerminalDropReason | None = None
    terminal_drop_error: str | None = None


@dataclass(frozen=True, slots=True)
class ClaimedRow:
    """An outbox row this batch holds the lease on."""

    id: int
    workspace_id: uuid.UUID
    kind: str
    """The trigger kind the event is for (``event_outbox.kind``)."""
    source_id: uuid.UUID | None
    occurrence_key: str
    # The normalized event exactly as ingest stored it (JSONB). It is handed to
    # workflows as their trigger input unchanged, so it stays a plain mapping.
    payload: dict[str, Any]
    attempts: int
    lease_until: datetime
    """The ``next_attempt_at`` this claim set. It fences the finish: no later
    claim, release or retry can set the same value again, unlike ``attempts``,
    which a release gives back."""
    chain: tuple[uuid.UUID, ...] = ()
    """The triggers that led to the event (``tracecat.triggers.chain``). Each
    target starts with this chain plus its own trigger."""
    trigger_id: uuid.UUID | None = None
    """The trigger the event was queued for; None for an event from a source."""


@dataclass(frozen=True, slots=True)
class WorkflowTarget:
    binding_id: uuid.UUID
    workflow_id: uuid.UUID
    trigger_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class AgentTarget:
    binding_id: uuid.UUID
    agent_preset_id: uuid.UUID
    instruction: str
    trigger_name: str
    trigger_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class ExtensionTarget:
    """A binding of a trigger extension's target type: it feeds another trigger.

    The extension that registered ``target_type`` starts it
    (``tracecat.triggers.extensions.TargetDispatcher``).
    """

    binding_id: uuid.UUID
    workspace_id: uuid.UUID
    target_type: str
    target_trigger_id: uuid.UUID
    trigger_name: str
    trigger_id: uuid.UUID


type Target = WorkflowTarget | AgentTarget | ExtensionTarget


@dataclass(frozen=True, slots=True)
class PublishedWorkflow:
    dsl: DSLInput
    registry_lock: RegistryLock | None


@dataclass(frozen=True, slots=True)
class ClaimedBatch:
    """The rows one pick found and the subset this dispatcher claimed."""

    picked: int
    rows: tuple[ClaimedRow, ...]


@dataclass(frozen=True, slots=True)
class Backlog:
    """Alert inputs: the oldest ready row's wait and the stopped rows."""

    has_ready_rows: bool
    oldest_ready_age_seconds: float
    stopped_rows: int | None
    """None when this read did not count them."""


@dataclass(frozen=True, slots=True)
class BatchResult:
    picked: int
    claimed: int
    delivered: int
    retrying: int
    stopped: int
    deferred: int = 0
    partial: int = 0
    undelivered: int = 0
