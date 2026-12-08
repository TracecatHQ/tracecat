"""Internal domain types for cached compiled template actions.

Kept out of `schemas.py` for type-layer separation and intentionally not named
`types.py` because `minimal_runner.py` is executed directly as a script inside
`tracecat/executor/`, putting this directory on `sys.path[0]` where `types.py`
would shadow Python's stdlib `types` module.
"""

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
