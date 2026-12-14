"""Domain types for change sets."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from tracecat.change_sets.enums import ChangeActorType, ChangeVia, OverrideKind


@dataclass(frozen=True, slots=True)
class ActorIdentity:
    """The actor of a request, and how it acted."""

    type: ChangeActorType
    id: uuid.UUID | None = None
    via: ChangeVia | None = None
    on_behalf_of_user_id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class AgentActor:
    """An agent that made changes outside its own tool calls.

    For example, the reply an agent posts when its case comment mention
    finishes. The request has no agent context then, so the caller names it.
    """

    session_id: uuid.UUID
    on_behalf_of_user_id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class CurrentChangeSet:
    """The change set of the current transaction, and whether a person made it."""

    id: uuid.UUID
    human: bool
    """A user acting directly: not an agent, and not via a workflow or MCP.

    Only a human's change lines look up the line they supersede, so
    automated writes pay nothing for override tracking.
    """


@dataclass(frozen=True, slots=True)
class OverrideFilters:
    """Which overrides to list. Every filter is optional."""

    case_id: uuid.UUID | None = None
    """Only this case's. Excludes table rows."""
    table_id: uuid.UUID | None = None
    """Only this table's rows. Excludes cases."""
    row_id: uuid.UUID | None = None
    """Only this row; needs ``table_id``."""
    agent_preset_version_id: uuid.UUID | None = None
    """Only overrides of changes an agent made with this preset version."""
    since: datetime | None = None
    """Only people's changes made at or after this time."""
    until: datetime | None = None
    """Only people's changes made before this time."""


@dataclass(frozen=True, slots=True)
class OverrideRow:
    """One override as the overrides query selects it, before actors are looked up."""

    kind: OverrideKind
    id: uuid.UUID
    case_id: uuid.UUID | None
    field_key: str | None
    table_id: uuid.UUID | None
    row_id: uuid.UUID | None
    columns: list[str] | None
    old: Any
    new: Any
    created_at: datetime
    change_set_id: uuid.UUID
    overridden_id: uuid.UUID
    overridden_old: Any
    overridden_value: Any
    overridden_at: datetime
    overridden_change_set_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class OverrideExportCutOff:
    """An export stopped before its last record: resume it from ``next_cursor``."""

    next_cursor: str


@dataclass(frozen=True, slots=True)
class ChangedValues:
    """The keys whose value changed, each before and after.

    Keys are setting names and values whatever JSON the setting holds, which
    is why these are plain dictionaries.
    """

    old: dict[str, Any]
    new: dict[str, Any]
