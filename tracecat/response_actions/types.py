from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass

from tracecat.dsl.common import DSLInput
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.registry.lock.types import RegistryLock
from tracecat.response_actions.enums import D3FENDTactic


@dataclass(frozen=True, slots=True)
class ResponseActionRunTarget:
    """What the workflow engine needs to start a run of a response action."""

    wf_id: WorkflowUUID
    dsl: DSLInput
    registry_lock: RegistryLock | None
    title: str
    alias: str | None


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
class D3FENDTechnique:
    """A MITRE D3FEND technique from the bundled catalog."""

    id: str
    name: str
    tactic: D3FENDTactic
    parent_id: str | None
    url: str


@dataclass(frozen=True, slots=True)
class D3FENDCatalog:
    """The bundled MITRE D3FEND techniques, keyed by ID in matrix order."""

    version: str
    techniques: Mapping[str, D3FENDTechnique]
