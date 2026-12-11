from __future__ import annotations

import datetime
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypedDict

from pydantic import BaseModel, ConfigDict

from tracecat.dsl.common import DSLInput
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.registry.lock.types import RegistryLock
from tracecat.response_actions.enums import DefendTactic, ResponseActionKind

if TYPE_CHECKING:
    from tracecat.response_actions.schemas import (
        ResponseActionCallRead,
        ResponseActionClassificationRead,
    )


@dataclass(frozen=True, slots=True)
class ResponseActionRunTarget:
    """What the workflow engine needs to start a run of a response action."""

    wf_id: WorkflowUUID
    dsl: DSLInput
    registry_lock: RegistryLock | None
    title: str
    alias: str | None
    agent_session_id: uuid.UUID | None = None
    """The session an agent target runs in, created before the run starts."""


@dataclass(frozen=True, slots=True)
class ResponseActionTarget:
    """What a response action runs, or what its revert or check runs."""

    workflow_id: uuid.UUID | None = None
    action_name: str | None = None
    agent_preset_id: uuid.UUID | None = None
    prompt: str | None = None
    args: dict[str, Any] | None = None

    @property
    def is_set(self) -> bool:
        return (
            self.workflow_id is not None
            or self.action_name is not None
            or self.agent_preset_id is not None
        )

    @property
    def runs_as_action(self) -> bool:
        """Whether it runs as a one-step workflow, as an action or an agent does."""
        return self.workflow_id is None


@dataclass(slots=True)
class RunRevertState:
    """How a run relates to reverts."""

    response_action_id: uuid.UUID | None = None
    """The response action it is a run, a revert or a check of."""
    has_revert: bool = False
    """Whether its response action has a revert that applies to it."""
    has_check: bool = False
    """Whether its response action has a check that applies to it."""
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
class AgentRunSession:
    """The session an agent ran in for a run of a response action."""

    session_id: uuid.UUID
    awaiting_approval: bool
    """Whether a tool call of the session waits to be approved."""
    agent_preset_id: uuid.UUID | None = None
    """The agent the run ran, which may differ from the one it runs today."""
    agent_name: str | None = None


@dataclass(frozen=True, slots=True)
class CommentRunTarget:
    """The run a comment command starts, as the comment records it.

    ``id`` is the workflow ID, or the response action ID for a registry action
    or an agent, which ``action_response_action_id`` then repeats.
    """

    id: uuid.UUID
    title: str
    alias: str | None
    action_response_action_id: uuid.UUID | None
    action_name: str | None
    response_action_id: uuid.UUID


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


@dataclass(frozen=True, slots=True)
class AgentSummary:
    """Slug and display name of an active agent preset."""

    slug: str
    name: str


@dataclass(frozen=True, slots=True)
class WorkflowSummary:
    """Alias and display title of a workflow referenced by a response action call."""

    alias: str | None
    title: str


@dataclass(frozen=True, slots=True)
class RunKey:
    """Identifies one workflow run attempt by execution ID and Temporal run ID."""

    wf_exec_id: str
    run_id: str


class StoredClassification(TypedDict, total=False):
    """Persisted security framework technique IDs on a response action."""

    defend: list[str]


class AgentCallArgs(TypedDict):
    """Arguments of the ``ai.preset_agent`` step that runs an agent target."""

    preset: str
    user_prompt: str
    session_id: str


@dataclass(frozen=True, slots=True)
class BuiltCallPayload:
    """Resolved arguments and trigger payload for starting a revert or check."""

    action_args: dict[str, Any] | None
    payload: Any
    agent_prompt: str | None = None


class ResponseActionCommonFields(TypedDict):
    """Shared fields unpacked into ``ResponseActionRead`` across target kinds."""

    id: uuid.UUID
    ref: str
    kind: ResponseActionKind
    args: dict[str, Any] | None
    icon: str | None
    icon_color: str | None
    classification: ResponseActionClassificationRead
    revert: ResponseActionCallRead | None
    check: ResponseActionCallRead | None
    revertible: bool
    task_count: int
    created_at: datetime.datetime
    updated_at: datetime.datetime


class DefendTechniqueEntry(BaseModel):
    """One MITRE D3FEND technique entry in the bundled ``defend.json`` catalog."""

    model_config = ConfigDict(extra="ignore")

    id: str
    name: str
    tactic: DefendTactic
    parent_id: str | None
    url: str


class DefendCatalogFile(BaseModel):
    """Top-level schema for the bundled ``defend.json`` catalog file."""

    model_config = ConfigDict(extra="ignore")

    version: str
    techniques: list[DefendTechniqueEntry]
