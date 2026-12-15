"""Admin service operations for inspecting, overriding, and clearing bundled model matches."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import and_, select

from tracecat.agent.catalog.custom_matching import (
    candidate_from_profile,
    expected_row_modality,
    suggest_custom_base_model_candidates,
)
from tracecat.agent.catalog.enums import CatalogMatchSource
from tracecat.agent.catalog.schemas import CatalogModelMatchRead
from tracecat.agent.catalog.server_facts import resolve_catalog_model_match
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
    """Manage bundled model match overrides on org-scoped (custom and cloud) catalog rows."""

    service_name = "agent_catalog_match"

    async def _get_org_matchable_row(
        self, *, org_id: UUID, catalog_id: UUID
    ) -> AgentCatalog:
        stmt = select(AgentCatalog).where(
            and_(AgentCatalog.id == catalog_id, AgentCatalog.organization_id == org_id)
        )
        row = (await self.session.execute(stmt)).scalar_one_or_none()
        if row is None:
            raise TracecatNotFoundError(f"Catalog entry {catalog_id} not found")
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
        """Return an org catalog row's active match (override or auto) and ranked override options."""
        row = await self._get_org_matchable_row(org_id=org_id, catalog_id=catalog_id)
        resolution = resolve_catalog_model_match(
            organization_id=row.organization_id,
            model_provider=row.model_provider,
            model_name=row.model_name,
            matched_model_id=row.matched_model_id,
            match_source=row.match_source,
        )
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
            match_source=resolution.source,
            cleared_by_user=resolution.cleared_by_user,
            override_unavailable=resolution.override_unavailable,
            matched_entry=(
                candidate_from_profile(resolution.profile)
                if resolution.profile is not None
                else None
            ),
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
        """Set a persistent user override for an org catalog row (custom or cloud)."""
        row = await self._get_org_matchable_row(org_id=org_id, catalog_id=catalog_id)
        profile = resolve_match_target_profile(match_id)
        if profile is None or profile.facts.type not in MATCHABLE_MODEL_TYPES:
            raise TracecatValidationError(f"Unknown bundled model match: {match_id!r}")
        expected_type = expected_row_modality(row.model_name, row.model_metadata)
        if profile.facts.type != expected_type:
            raise TracecatValidationError(
                f"Cannot match {expected_type} model {row.model_name!r} to "
                f"{profile.facts.type} entry {match_id!r}"
            )
        row.matched_model_id = profile.stored_override_key
        row.match_source = CatalogMatchSource.USER.value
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
        """Override an org catalog row to unmatched / no price; persists across refreshes."""
        row = await self._get_org_matchable_row(org_id=org_id, catalog_id=catalog_id)
        row.matched_model_id = None
        row.match_source = CatalogMatchSource.USER.value
        await self.session.flush()
        return row
