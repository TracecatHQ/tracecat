"""Catalog facts of the models agents select, and advisory context-window warnings."""

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any, Protocol
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.catalog.server_facts import resolve_catalog_row_facts
from tracecat.agent.catalog.types import (
    AZURE_MODEL_ID_METADATA_KEY,
    BEDROCK_FOUNDATION_MODEL_METADATA_KEY,
    CatalogModelFacts,
    ModelContextWindowWarning,
    ModelKey,
    ModelSelection,
)
from tracecat.db.engine import get_async_session_tenant_context_manager
from tracecat.db.models import AgentCatalog
from tracecat.logger import logger

MIN_AGENT_CONTEXT_WINDOW_TOKENS = 64_000
"""Recommended minimum context window for an agent model (advisory only).

A runtime's prompt and tool schemas plus its compaction headroom need about 54k
tokens; this rounds that up. Models below this still save and run with a warning."""


class CatalogModelSelection(Protocol):
    """An agent's model: its catalog row, or provider and name on legacy configs."""

    @property
    def catalog_id(self) -> UUID | None: ...

    @property
    def model_provider(self) -> str: ...

    @property
    def model_name(self) -> str: ...


def get_context_window_warning(
    model_name: str,
    facts: CatalogModelFacts,
) -> ModelContextWindowWarning | None:
    """Return an advisory warning when the model's window is below the recommended minimum.

    Returns ``None`` when the context window is unknown or meets the minimum.
    """
    if (
        facts.max_input_tokens is None
        or facts.max_input_tokens >= MIN_AGENT_CONTEXT_WINDOW_TOKENS
    ):
        return None
    return ModelContextWindowWarning(
        max_input_tokens=facts.max_input_tokens,
        recommended_min_tokens=MIN_AGENT_CONTEXT_WINDOW_TOKENS,
        message=(
            f"Model {model_name} has a {facts.max_input_tokens:,}-token context window, "
            f"below the recommended {MIN_AGENT_CONTEXT_WINDOW_TOKENS:,}-token minimum for agents."
        ),
    )


def log_context_window_warnings(
    *,
    session_id: object,
    models_with_facts: Sequence[tuple[str, CatalogModelFacts]],
) -> None:
    """Emit one structured warning log per run if any model is below the recommended minimum."""
    flagged: list[tuple[str, ModelContextWindowWarning]] = []
    for model_name, facts in models_with_facts:
        if warning := get_context_window_warning(model_name, facts):
            flagged.append((model_name, warning))
    if not flagged:
        return
    primary_model, primary_warning = flagged[0]
    extra: dict[str, object] = {
        "session_id": str(session_id),
        "model_name": primary_model,
        "max_input_tokens": primary_warning.max_input_tokens,
        "recommended_min_tokens": primary_warning.recommended_min_tokens,
    }
    if len(flagged) > 1:
        extra["affected_models"] = [
            {"model_name": name, "max_input_tokens": warning.max_input_tokens}
            for name, warning in flagged
        ]
    logger.warning(
        "Agent model context window is below recommended minimum",
        **extra,
    )


# Keys naming the underlying target model for request routing (foundation IDs beat ARNs;
# deployment names are excluded because they are customer aliases, not model IDs).
_CLOUD_TARGET_MODEL_KEYS: dict[str, tuple[str, ...]] = {
    "bedrock": (
        BEDROCK_FOUNDATION_MODEL_METADATA_KEY,
        "base_model",
        "inference_profile_id",
        "model_id",
    ),
    "azure_openai": (AZURE_MODEL_ID_METADATA_KEY, "base_model"),
    "azure_ai": ("azure_ai_model_name", "base_model"),
    "vertex_ai": ("vertex_model", "base_model"),
}


def catalog_target_model_name(
    model_provider: str, metadata: Mapping[str, Any] | None
) -> str | None:
    """Return the provider model a cloud row's requests reach, if its metadata names one."""
    for key in _CLOUD_TARGET_MODEL_KEYS.get(model_provider, ()):
        match (metadata or {}).get(key):
            case str(value) if value:
                return value
    return None


def visible_to_organization(org_id: UUID) -> sa.ColumnElement[bool]:
    """Match platform rows and rows owned by ``org_id``."""
    return sa.or_(
        AgentCatalog.organization_id == org_id,
        AgentCatalog.organization_id.is_(None),
    )


def selected_model_row(selection: CatalogModelSelection) -> sa.ColumnElement[bool]:
    """Match a selection's catalog row, else the platform row for its model."""
    if selection.catalog_id is not None:
        return AgentCatalog.id == selection.catalog_id
    return sa.and_(
        AgentCatalog.organization_id.is_(None),
        AgentCatalog.model_provider == selection.model_provider,
        AgentCatalog.model_name == selection.model_name,
    )


async def query_selected_model_facts(
    session: AsyncSession,
    *,
    org_id: UUID,
    selections: Sequence[CatalogModelSelection],
) -> list[CatalogModelFacts]:
    """Return each selection's facts, in order, from one query over rows visible to ``org_id``."""
    keys = [
        ModelSelection(
            selection.catalog_id, selection.model_provider, selection.model_name
        )
        for selection in selections
    ]
    if not keys:
        return []
    rows = await session.execute(
        select(
            AgentCatalog.id,
            AgentCatalog.organization_id,
            AgentCatalog.model_provider,
            AgentCatalog.model_name,
            AgentCatalog.model_metadata,
            AgentCatalog.matched_model_id,
            AgentCatalog.match_source,
        ).where(
            sa.or_(*(selected_model_row(key) for key in dict.fromkeys(keys))),
            visible_to_organization(org_id),
        )
    )
    facts_by_id: dict[UUID, CatalogModelFacts] = {}
    platform_facts_by_model: dict[ModelKey, CatalogModelFacts] = {}
    for (
        row_id,
        organization_id,
        provider,
        name,
        metadata,
        matched_model_id,
        match_source,
    ) in rows.tuples().all():
        facts = resolve_catalog_row_facts(
            metadata,
            organization_id=organization_id,
            model_provider=provider,
            model_name=name,
            matched_model_id=matched_model_id,
            match_source=match_source,
        )
        if cloud_target := catalog_target_model_name(provider, metadata):
            facts = replace(facts, target_model_name=cloud_target)
        facts_by_id[row_id] = facts
        if organization_id is None:
            platform_facts_by_model[ModelKey(provider, name)] = facts
    # A selection without a visible row states no facts.
    return [
        (
            facts_by_id.get(key.catalog_id)
            if key.catalog_id is not None
            else platform_facts_by_model.get(
                ModelKey(key.model_provider, key.model_name)
            )
        )
        or CatalogModelFacts()
        for key in keys
    ]


async def load_selected_model_facts(
    organization_id: UUID, selections: Sequence[CatalogModelSelection]
) -> list[CatalogModelFacts]:
    """Return each selection's catalog facts, in the order given, from one query."""
    async with get_async_session_tenant_context_manager(
        organization_id=organization_id
    ) as session:
        return await query_selected_model_facts(
            session, org_id=organization_id, selections=selections
        )
