"""Admin service operations and guarded auto-match writes for bundled model matches."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import and_, select
from sqlalchemy.dialects.postgresql import Insert
from sqlalchemy.orm.attributes import set_committed_value

from tracecat.agent.catalog.custom_matching import (
    candidate_from_profile,
    expected_row_modality,
    suggest_custom_base_model_candidates,
)
from tracecat.agent.catalog.enums import CatalogMatchSource
from tracecat.agent.catalog.schemas import CatalogModelMatchRead
from tracecat.agent.catalog.server_facts import (
    AutoMatchAssignment,
    compute_stored_auto_match,
    resolve_catalog_model_match,
)
from tracecat.agent.catalog.snapshot import (
    MATCHABLE_MODEL_TYPES,
    resolve_match_target_profile,
)
from tracecat.audit.logger import audit_log
from tracecat.authz.controls import require_scope
from tracecat.db.models import AgentCatalog
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.service import BaseService

type _SyncCandidateRow = tuple[
    UUID, str, str, Mapping[str, Any] | None, str | None, CatalogMatchSource | None
]


def auto_match_upsert_columns(
    stmt: Insert,
    *,
    preserve_when: sa.ColumnElement[bool] | None = None,
) -> dict[str, Any]:
    """Return ``ON CONFLICT DO UPDATE`` column expressions that never overwrite user rows."""
    preserve: sa.ColumnElement[bool] = (
        AgentCatalog.match_source == CatalogMatchSource.USER
    )
    if preserve_when is not None:
        preserve = sa.or_(preserve, preserve_when)
    return {
        "matched_model_id": sa.case(
            (preserve, AgentCatalog.matched_model_id),
            else_=stmt.excluded.matched_model_id,
        ),
        "match_source": sa.case(
            (preserve, AgentCatalog.match_source),
            else_=stmt.excluded.match_source,
        ),
    }


def _needs_auto_match_sync(matched_model_id: str | None) -> bool:
    """Whether a non-user org row needs matching (unmatched or stored target disappeared)."""
    if matched_model_id is None:
        return True
    profile = resolve_match_target_profile(matched_model_id)
    return profile is None or profile.facts.type not in MATCHABLE_MODEL_TYPES


def _compute_sync_updates(
    rows: Sequence[_SyncCandidateRow],
) -> list[tuple[UUID, AutoMatchAssignment]]:
    """Compute changed auto-match assignments off the event loop for rows that need sync."""
    updates: list[tuple[UUID, AutoMatchAssignment]] = []
    for row_id, provider, model_name, metadata, matched_id, match_source in rows:
        if not _needs_auto_match_sync(matched_id):
            continue
        assignment = compute_stored_auto_match(provider, model_name, metadata or {})
        if (
            assignment.matched_model_id != matched_id
            or assignment.match_source != match_source
        ):
            updates.append((row_id, assignment))
    return updates


class AgentCatalogMatchService(BaseService):
    """Manage bundled model match overrides and guarded auto-match writes on org rows."""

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

    async def apply_auto_match(self, row: AgentCatalog) -> AutoMatchAssignment | None:
        """Recompute and write an auto-match on ``row`` guarded against concurrent user edits.

        Flushes pending row changes first, then issues a conditional ``UPDATE``
        requiring ``match_source IS DISTINCT FROM 'user'``. If a concurrent user
        override/clear won the race, refreshes the row's match fields from DB
        and returns ``None``.
        """
        if row.match_source == CatalogMatchSource.USER:
            return None
        assignment = compute_stored_auto_match(
            row.model_provider, row.model_name, row.model_metadata or {}
        )
        await self.session.flush()
        result = await self.session.execute(
            sa.update(AgentCatalog)
            .where(
                AgentCatalog.id == row.id,
                AgentCatalog.match_source.is_distinct_from(CatalogMatchSource.USER),
            )
            .values(
                matched_model_id=assignment.matched_model_id,
                match_source=assignment.match_source,
            )
            .returning(AgentCatalog.id)
            .execution_options(synchronize_session=False)
        )
        if result.scalar_one_or_none() is None:
            await self.session.refresh(
                row, attribute_names=["matched_model_id", "match_source"]
            )
            return None
        set_committed_value(row, "matched_model_id", assignment.matched_model_id)
        set_committed_value(row, "match_source", assignment.match_source)
        return assignment

    async def sync_auto_matched_org_rows(self) -> int:
        """Backfill unmatched org rows and repair stale ``auto`` matches without committing.

        Only inspects rows whose stored match is unset or no longer resolves in
        the current snapshot, runs CPU-bound matching off the event loop, and
        writes each update guarded by ``match_source IS DISTINCT FROM 'user'``.
        The caller owns the transaction commit.
        """
        result = await self.session.execute(
            select(
                AgentCatalog.id,
                AgentCatalog.model_provider,
                AgentCatalog.model_name,
                AgentCatalog.model_metadata,
                AgentCatalog.matched_model_id,
                AgentCatalog.match_source,
            ).where(
                AgentCatalog.organization_id.is_not(None),
                AgentCatalog.match_source.is_distinct_from(CatalogMatchSource.USER),
            )
        )
        rows: list[_SyncCandidateRow] = [tuple(row) for row in result.tuples().all()]
        if not rows:
            return 0
        updates = await asyncio.to_thread(_compute_sync_updates, rows)
        updated = 0
        for row_id, assignment in updates:
            update_result = await self.session.execute(
                sa.update(AgentCatalog)
                .where(
                    AgentCatalog.id == row_id,
                    AgentCatalog.match_source.is_distinct_from(CatalogMatchSource.USER),
                )
                .values(
                    matched_model_id=assignment.matched_model_id,
                    match_source=assignment.match_source,
                )
                .returning(AgentCatalog.id)
                .execution_options(synchronize_session=False)
            )
            if update_result.scalar_one_or_none() is not None:
                updated += 1
        if updated:
            await self.session.flush()
        return updated

    @require_scope("agent:read")
    async def get_catalog_model_match(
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
            match_state=resolution.state,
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
        expected_type = expected_row_modality(
            row.model_provider, row.model_name, row.model_metadata
        )
        if profile.facts.type != expected_type:
            raise TracecatValidationError(
                f"Cannot match {expected_type} model {row.model_name!r} to "
                f"{profile.facts.type} entry {match_id!r}"
            )
        row.matched_model_id = profile.stored_override_key
        row.match_source = CatalogMatchSource.USER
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
        row.match_source = CatalogMatchSource.USER
        await self.session.flush()
        return row
