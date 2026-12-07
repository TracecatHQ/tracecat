from __future__ import annotations

import datetime
import uuid
from collections.abc import Mapping
from dataclasses import dataclass

from tracecat.dsl.common import DSLInput
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.registry.lock.types import RegistryLock
from tracecat.response_actions.enums import DefendTactic


@dataclass(frozen=True, slots=True)
class ResponseActionRunTarget:
    """What the workflow engine needs to start a run of a response action."""

    wf_id: WorkflowUUID
    dsl: DSLInput
    registry_lock: RegistryLock | None
    title: str
    alias: str | None


@dataclass(slots=True)
class RunRevertState:
    """How a run relates to reverts."""

    has_revert: bool = False
    """Whether its response action has a revert that applies to it."""
    is_check: bool = False
    """Whether it checks a run."""
    revert_started_at: datetime.datetime | None = None
    """When a revert of it was started, even if that run is not known yet."""
    reverted_by: str | None = None
    """The run that reverts it."""
    reverts: str | None = None
    """The run it reverts."""
    reverts_run_id: str | None = None
    """The Temporal run ID of the run it reverts, which a reset changes."""


@dataclass(frozen=True, slots=True)
class CommentRunTarget:
    """The run a comment command starts, as the comment records it.

    ``id`` is the workflow ID, or the response action ID for a registry action.
    """

    id: uuid.UUID
    title: str
    alias: str | None
    action_response_action_id: uuid.UUID | None
    action_name: str | None


@dataclass(frozen=True, slots=True)
class DefendTechnique:
    """A MITRE D3FEND technique from the bundled catalog."""

    id: str
    name: str
    tactic: DefendTactic
    parent_id: str | None
    url: str


@dataclass(frozen=True, slots=True)
class DefendCatalog:
    """The bundled MITRE D3FEND techniques, keyed by ID in matrix order."""

    version: str
    techniques: Mapping[str, DefendTechnique]
