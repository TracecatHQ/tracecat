from __future__ import annotations

import uuid
from dataclasses import dataclass

from tracecat.dsl.common import DSLInput
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.registry.lock.types import RegistryLock


@dataclass(frozen=True, slots=True)
class TaskActionRunTarget:
    """What the workflow engine needs to start a run of a task action."""

    wf_id: WorkflowUUID
    dsl: DSLInput
    registry_lock: RegistryLock | None
    title: str
    alias: str | None


@dataclass(frozen=True, slots=True)
class CommentRunTarget:
    """The run a comment command starts, as the comment records it.

    ``id`` is the workflow ID, or the task action ID for a registry action.
    """

    id: uuid.UUID
    title: str
    alias: str | None
    action_task_action_id: uuid.UUID | None
