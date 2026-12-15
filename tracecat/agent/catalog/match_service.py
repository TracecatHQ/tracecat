"""Admin service operations for suggesting, confirming, and clearing bundled model matches."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import and_, select

from tracecat.agent.catalog.custom_matching import (
    resolve_match_candidate,
    suggest_custom_base_model_candidates,
)
from tracecat.agent.catalog.schemas import CatalogModelMatchRead
from tracecat.agent.catalog.server_facts import is_custom_catalog_row
from tracecat.agent.catalog.snapshot import (
    MATCHABLE_MODEL_TYPES,
    resolve_match_target_profile,
)
from tracecat.audit.logger import audit_log
from tracecat.authz.controls import require_scope
from tracecat.db.models import AgentCatalog
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.service import BaseService


class AgentCatalogMatchService(BaseService):
    """Manage user-confirmed bundled model matches on custom-provider catalog rows."""

    service_name = "agent_catalog_match"

    async def _get_custom_matchable_row(
        self, *, org_id: UUID, catalog_id: UUID
    ) -> AgentCatalog:
        stmt = select(AgentCatalog).where(
            and_(AgentCatalog.id == catalog_id, AgentCatalog.organization_id == org_id)
        )
        row = (await self.session.execute(stmt)).scalar_one_or_none()
        if row is None:
            raise TracecatNotFoundError(f"Catalog entry {catalog_id} not found")
        if not is_custom_catalog_row(row.organization_id, row.model_provider):
            raise TracecatValidationError(
                f"Cloud provider {row.model_provider!r} rows are matched automatically "
                "and cannot be manually linked"
            )
        return row

    @require_scope("agent:read")
    async def suggest_catalog_model_match(
        self,
        *,
        org_id: UUID,
        catalog_id: UUID,
        query: str | None = None,
        limit: int = 20,
    ) -> CatalogModelMatchRead:
        """Return a custom-provider row's current match and ranked provider-specific suggestions."""
        row = await self._get_custom_matchable_row(org_id=org_id, catalog_id=catalog_id)
        candidates = suggest_custom_base_model_candidates(
            row.model_provider,
            row.model_name,
            row.model_metadata,
            query=query,
            limit=limit,
        )
        return CatalogModelMatchRead(
            catalog_id=row.id,
            model_provider=row.model_provider,
            model_name=row.model_name,
            matched_model_id=row.matched_model_id,
            match_suggestions_dismissed=row.match_suggestions_dismissed,
            matched_entry=resolve_match_candidate(row.matched_model_id),
            suggestions=candidates,
        )

    @require_scope("agent:update")
    @audit_log(resource_type="agent_catalog", action="update")
    async def set_catalog_model_match(
        self,
        *,
        org_id: UUID,
        catalog_id: UUID,
        match_id: str,
    ) -> AgentCatalog:
        """Confirm or change a custom-provider row's bundled model match (sets limits, levels, and price)."""
        row = await self._get_custom_matchable_row(org_id=org_id, catalog_id=catalog_id)
        profile = resolve_match_target_profile(match_id)
        if profile is None or profile.facts.type not in MATCHABLE_MODEL_TYPES:
            raise TracecatValidationError(f"Unknown bundled model match: {match_id!r}")
        row.matched_model_id = profile.match_id
        row.match_suggestions_dismissed = False
        await self.session.flush()
        return row

    @require_scope("agent:update")
    @audit_log(resource_type="agent_catalog", action="update")
    async def clear_catalog_model_match(
        self,
        *,
        org_id: UUID,
        catalog_id: UUID,
    ) -> AgentCatalog:
        """Clear a custom-provider row's bundled model match, removing inherited facts and pricing."""
        row = await self._get_custom_matchable_row(org_id=org_id, catalog_id=catalog_id)
        row.matched_model_id = None
        row.match_suggestions_dismissed = True
        await self.session.flush()
        return row
