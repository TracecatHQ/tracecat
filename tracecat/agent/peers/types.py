"""Domain types for agent peer messaging."""

import uuid
from dataclasses import dataclass
from enum import StrEnum

from tracecat.exceptions import TracecatAuthorizationError, TracecatException


class PeerBudget(StrEnum):
    """The loop budget that refused a peer message."""

    HOPS = "hops"
    TURNS = "turns"


class PeerDelivery(StrEnum):
    """How a peer message reached its recipient."""

    STARTED = "started"
    """The recipient was idle; the message started a turn."""
    QUEUED = "queued"
    """The recipient was busy; the message waits behind its running turn."""
    STEERED = "steered"
    """The recipient was busy; the message joined its running turn."""
    UNCERTAIN = "uncertain"
    """The outcome was lost; the message may have arrived. Sending it again may
    deliver it twice."""


class PeerAccessError(TracecatAuthorizationError):
    """The sender or recipient is not in the same peer group."""


class PeerBudgetExceededError(TracecatException):
    """Delivering the message would exceed one of the group's loop budgets."""

    def __init__(self, message: str, *, budget: PeerBudget) -> None:
        super().__init__(message, detail={"budget": budget.value})
        self.budget = budget


class PeerBusyError(TracecatException):
    """The recipient is busy and its backend cannot queue or steer the message."""


@dataclass(frozen=True, slots=True)
class PeerInfo:
    """A session the caller may message."""

    session_id: uuid.UUID
    title: str


@dataclass(frozen=True, slots=True)
class PeerTicket:
    """A peer message admitted by the group's budgets, not yet delivered."""

    message_id: uuid.UUID
    group_id: uuid.UUID
    hop_count: int


@dataclass(frozen=True, slots=True)
class PeerDeliveryResult:
    """Where a peer message went."""

    message_id: uuid.UUID
    delivery: PeerDelivery
    run_id: uuid.UUID | None
    """The run the message started or joined; None when the outcome is unknown."""
    hop_count: int
