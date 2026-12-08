"""Internal domain types for executor runtime state."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pydantic import BaseModel

    from tracecat.registry.actions.schemas import TemplateActionDefinition


@dataclass(frozen=True, slots=True)
class CompiledTemplateAction:
    """Cached validated template definition and compiled args model.

    Bound by identity to the read-only `template_definition` dict it was
    derived from so replacing or copying `template_definition` cannot return
    stale artifacts.
    """

    source: dict[str, Any]
    definition: TemplateActionDefinition
    args_model: type[BaseModel] | None = None
