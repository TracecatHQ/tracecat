"""Domain types for workflow events."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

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

    metadata: dict[str, Any]
    """Title, description, status, alias, error handler, icon and version."""
    definition: dict[str, Any]
    """Draft definition settings other than its actions."""
    actions: dict[str, Any]
    """Each draft action's definition by ref, with edges naming source refs."""
    schedules: dict[uuid.UUID, dict[str, Any]]
    """Each schedule's settings by schedule ID."""
    case_trigger: dict[str, Any]
    """The case trigger's settings; empty when it has none."""
