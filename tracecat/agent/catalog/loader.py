"""Load platform catalog on startup."""

import logging

from tracecat.agent.catalog.bundled import (
    iter_platform_catalog_entries,
    read_platform_catalog_document,
)
from tracecat.agent.catalog.match_service import AgentCatalogMatchService
from tracecat.agent.catalog.service import AgentCatalogService, PlatformCatalogEntry
from tracecat.db.engine import get_async_session_bypass_rls_context_manager

logger = logging.getLogger(__name__)


def get_platform_catalog_models() -> list[PlatformCatalogEntry]:
    """Load and parse platform_catalog.json.

    Returns a list of ``PlatformCatalogEntry`` rows (model_provider,
    model_name, metadata); malformed rows are skipped. Empty list if the
    bundled file is missing or invalid so API startup stays resilient to
    packaging issues.
    """
    return [
        PlatformCatalogEntry(
            model_provider=entry.model_provider,
            model_name=entry.model_name,
            metadata=entry.metadata,
        )
        for entry in iter_platform_catalog_entries(read_platform_catalog_document())
    ]


async def load_platform_catalog_on_startup() -> None:
    """Load the platform catalog from JSON on API startup (non-blocking).

    Idempotent: ``AgentCatalogService.upsert_platform_catalog`` runs a single
    ``INSERT ... ON CONFLICT DO UPDATE`` so every platform model lands in one
    statement and one transaction. Edits to ``platform_catalog.json`` propagate
    on next startup without any manual reset. Runs as a fire-and-forget task
    so API boot is not blocked on DB roundtrips.
    """
    try:
        async with get_async_session_bypass_rls_context_manager() as session:
            service = AgentCatalogService(session=session)
            upserted = await service.upsert_platform_catalog(
                get_platform_catalog_models()
            )
            match_service = AgentCatalogMatchService(session=session)
            synced = await match_service.sync_auto_matched_org_rows()
            if synced:
                await session.commit()
            logger.info(
                f"Platform catalog loaded: {upserted} models upserted, "
                f"{synced} org model matches synced"
            )
    except Exception as e:
        logger.error(f"Unexpected error loading platform catalog: {e}")
