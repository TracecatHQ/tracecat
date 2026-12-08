"""Domain types for workflow events."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class WorkflowState:
    """What a workflow update event compares: its settings at one moment, as JSON.

    Each section maps a setting name to the JSON it holds, so these are plain
    dictionaries. Layout is left out, so layout-only changes are not activity.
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
