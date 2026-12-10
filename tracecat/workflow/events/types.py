"""Domain types for workflow events."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from tracecat.workflow.events.enums import WorkflowUpdateSection

ALL_SECTIONS = frozenset(WorkflowUpdateSection)
"""Every part of a workflow an update event compares."""

DRAFT_SECTIONS = frozenset(
    {
        WorkflowUpdateSection.METADATA,
        WorkflowUpdateSection.DEFINITION,
        WorkflowUpdateSection.ACTIONS,
    }
)
"""The workflow's settings and its draft actions, which action and graph edits change."""


@dataclass(frozen=True, slots=True)
class WorkflowState:
    """What a workflow update event compares: its settings at one moment.

    Each section maps a setting name to its value as the database returns it,
    so these are plain dictionaries. Sections not captured are empty. Layout
    is left out, so layout-only changes are not activity.
    """

    metadata: dict[str, object]
    """Title, description, status, alias, error handler, icon and version."""
    definition: dict[str, object]
    """Draft definition settings other than its actions."""
    actions: dict[str, object]
    """Each draft action's definition by ref, with edges naming source refs."""
    schedules: dict[uuid.UUID, dict[str, object]]
    """Each schedule's settings by schedule ID."""
    case_trigger: dict[str, object]
    """The case trigger's settings; empty when it has none."""
