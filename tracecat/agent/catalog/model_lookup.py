"""Catalog facts of the models agents select, and the context-window minimum they must meet."""

from collections.abc import Sequence
from typing import Protocol
from uuid import UUID

from tracecat.agent.catalog.service import AgentCatalogService
from tracecat.agent.catalog.types import CatalogModelFacts
from tracecat.db.engine import get_async_session_tenant_context_manager
from tracecat.exceptions import TracecatValidationError

MIN_AGENT_CONTEXT_WINDOW_TOKENS = 64_000
"""The smallest context window an agent runs in, on every runtime and at preset save.

A runtime's prompt and tool schemas plus its compaction headroom need about 54k
tokens; this rounds that up."""


class CatalogModelSelection(Protocol):
    """An agent's model: its catalog row, or provider and name on legacy configs."""

    @property
    def catalog_id(self) -> UUID | None: ...

    @property
    def model_provider(self) -> str: ...

    @property
    def model_name(self) -> str: ...


class ModelContextWindowTooSmallError(TracecatValidationError):
    """An agent's model has a context window below what its runtime needs."""

    def __init__(
        self, *, model_name: str, max_input_tokens: int, min_tokens: int
    ) -> None:
        super().__init__(
            f"Model {model_name} has a context window of {max_input_tokens:,} tokens;"
            f" agents need at least {min_tokens:,}. Choose a model with a larger window."
        )
        self.model_name = model_name
        self.max_input_tokens = max_input_tokens
        self.min_tokens = min_tokens


def require_context_window(
    model_name: str, facts: CatalogModelFacts, *, min_tokens: int
) -> None:
    """Raise if the model's catalog window is below ``min_tokens``.

    A row without a window passes; runtimes size it from their own fallback.
    """
    if facts.max_input_tokens is not None and facts.max_input_tokens < min_tokens:
        raise ModelContextWindowTooSmallError(
            model_name=model_name,
            max_input_tokens=facts.max_input_tokens,
            min_tokens=min_tokens,
        )


async def load_selected_model_facts(
    organization_id: UUID, selections: Sequence[CatalogModelSelection]
) -> list[CatalogModelFacts]:
    """Return each selection's catalog facts, in the order given.

    Selections of the same model share one lookup.
    """
    keys = [
        (selection.catalog_id, selection.model_provider, selection.model_name)
        for selection in selections
    ]
    facts: dict[tuple[UUID | None, str, str], CatalogModelFacts] = {}
    async with get_async_session_tenant_context_manager(
        organization_id=organization_id
    ) as session:
        catalog = AgentCatalogService(session)
        for key in dict.fromkeys(keys):
            catalog_id, model_provider, model_name = key
            facts[key] = await catalog.get_selected_model_facts(
                org_id=organization_id,
                catalog_id=catalog_id,
                model_provider=model_provider,
                model_name=model_name,
            )
    return [facts[key] for key in keys]
