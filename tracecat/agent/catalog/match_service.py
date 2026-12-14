"""Admin service operations for suggesting, confirming, and clearing models.dev links."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import and_, select

from tracecat.agent.catalog.cloud_matching import is_cloud_catalog_provider
from tracecat.agent.catalog.custom_matching import suggest_custom_base_model_candidates
from tracecat.agent.catalog.enums import ModelMatchSource
from tracecat.agent.catalog.model_lookup import visible_to_organization
from tracecat.agent.catalog.schemas import (
    CatalogModelMatchRead,
    ModelMatchCandidateRead,
)
from tracecat.agent.catalog.snapshot import load_base_models
from tracecat.audit.logger import audit_log
from tracecat.authz.controls import require_scope
from tracecat.db.models import AgentCatalog
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.service import BaseService


class AgentCatalogMatchService(BaseService):
    """Manage canonical models.dev base-model links on custom-provider catalog rows."""

    service_name = "agent_catalog_match"

    async def _get_custom_matchable_row(
        self, *, org_id: UUID, catalog_id: UUID
    ) -> AgentCatalog:
        stmt = select(AgentCatalog).where(
            and_(AgentCatalog.id == catalog_id, visible_to_organization(org_id))
        )
        row = (await self.session.execute(stmt)).scalar_one_or_none()
        if row is None or row.organization_id is None or row.organization_id != org_id:
            raise TracecatNotFoundError(f"Catalog entry {catalog_id} not found")
        if is_cloud_catalog_provider(row.model_provider):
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
        limit: int = 5,
    ) -> CatalogModelMatchRead:
        """Return a custom-provider row's current models.dev link and ranked suggestions."""
        row = await self._get_custom_matchable_row(org_id=org_id, catalog_id=catalog_id)
        candidates = suggest_custom_base_model_candidates(
            row.model_provider,
            row.model_name,
            row.model_metadata,
            limit=limit,
        )
        return CatalogModelMatchRead(
            catalog_id=row.id,
            model_provider=row.model_provider,
            model_name=row.model_name,
            matched_base_model=row.matched_base_model,
            matched_base_model_source=row.matched_base_model_source,
            suggestions=[
                ModelMatchCandidateRead(
                    base_model=c.base_model, name=c.name, score=c.score
                )
                for c in candidates
            ],
        )

    @require_scope("agent:update")
    @audit_log(resource_type="agent_catalog", action="update")
    async def set_catalog_model_match(
        self,
        *,
        org_id: UUID,
        catalog_id: UUID,
        base_model: str,
    ) -> AgentCatalog:
        """Confirm or change a custom-provider row's canonical models.dev base model link."""
        row = await self._get_custom_matchable_row(org_id=org_id, catalog_id=catalog_id)
        if base_model not in load_base_models():
            raise TracecatValidationError(
                f"Unknown canonical models.dev base model: {base_model!r}"
            )
        row.matched_base_model = base_model
        row.matched_base_model_source = ModelMatchSource.MANUAL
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
        """Clear a custom-provider row's models.dev link so refreshes do not re-suggest it."""
        row = await self._get_custom_matchable_row(org_id=org_id, catalog_id=catalog_id)
        row.matched_base_model = None
        row.matched_base_model_source = ModelMatchSource.CLEARED
        await self.session.flush()
        return row
