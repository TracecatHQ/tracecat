"""Shared Postgres seeding helper for agent usage counter and report tests."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG
from tracecat.auth.types import Role
from tracecat.db.models import (
    AgentCatalog,
    AgentPreset,
    AgentSession,
    Organization,
    Workspace,
)
from tracecat.identifiers import OrganizationID, WorkspaceID


@dataclass(frozen=True, slots=True)
class SeededUsageTenant:
    """Isolated tenant rows seeded once per test for usage suites."""

    sessions: async_sessionmaker[AsyncSession]
    org_id: OrganizationID
    ws1_id: WorkspaceID
    priced_catalog_id: uuid.UUID
    preset_id: uuid.UUID
    root_session_id: uuid.UUID
    child_session_id: uuid.UUID
    org_admin: Role


@asynccontextmanager
async def seed_usage_tenant(
    monkeypatch: pytest.MonkeyPatch,
    *,
    priced_rates: dict[str, float] | None = None,
    preset_on_root: bool = False,
) -> AsyncIterator[SeededUsageTenant]:
    """Create an isolated org, a workspace, a priced catalog row, a preset, and root/child sessions."""
    org_id = OrganizationID(str(uuid.uuid4()))
    ws1_id = WorkspaceID(str(uuid.uuid4()))
    engine = create_async_engine(TEST_DB_CONFIG.test_url, poolclass=NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(
        "tracecat.service.get_async_session_context_manager", lambda: sessions()
    )
    monkeypatch.setattr(
        "tracecat.agent.usage.rollup.get_async_session_bypass_rls_context_manager",
        lambda: sessions(),
    )
    rates = priced_rates or {
        "input_cost_per_token": 0.001,
        "output_cost_per_token": 0.002,
    }
    try:
        async with sessions() as session:
            session.add(
                Organization(
                    id=org_id,
                    name="Usage test org",
                    slug=f"usage-test-{org_id.hex[:8]}",
                )
            )
            await session.flush()
            session.add(Workspace(id=ws1_id, name="Alpha WS", organization_id=org_id))
            await session.flush()
            priced_catalog = AgentCatalog(
                organization_id=None,
                model_provider="anthropic",
                model_name=f"claude-priced-{org_id.hex[:8]}",
                model_metadata=rates,
            )
            preset = AgentPreset(
                workspace_id=ws1_id,
                name="Triage Agent",
                slug="triage-agent",
                model_provider="anthropic",
                model_name="claude-priced",
            )
            session.add_all([priced_catalog, preset])
            await session.flush()
            preset.catalog_id = priced_catalog.id
            root_session = AgentSession(
                title="Root session",
                workspace_id=ws1_id,
                entity_type="workflow",
                entity_id=uuid.uuid4(),
                agent_preset_id=preset.id if preset_on_root else None,
            )
            session.add(root_session)
            await session.flush()
            child_session = AgentSession(
                title="Child subagent session",
                workspace_id=ws1_id,
                entity_type="workflow",
                entity_id=uuid.uuid4(),
                spawned_by_session_id=root_session.id,
            )
            session.add(child_session)
            await session.commit()

            tenant = SeededUsageTenant(
                sessions=sessions,
                org_id=org_id,
                ws1_id=ws1_id,
                priced_catalog_id=priced_catalog.id,
                preset_id=preset.id,
                root_session_id=root_session.id,
                child_session_id=child_session.id,
                org_admin=Role(
                    type="user",
                    user_id=uuid.uuid4(),
                    service_id="tracecat-api",
                    organization_id=org_id,
                    workspace_id=ws1_id,
                    scopes=frozenset({"org:settings:read", "agent:read"}),
                ),
            )
        yield tenant
    finally:
        async with sessions() as session:
            await session.execute(sa.delete(Workspace).where(Workspace.id == ws1_id))
            await session.execute(
                sa.delete(Organization).where(Organization.id == org_id)
            )
            await session.execute(
                sa.delete(AgentCatalog).where(
                    AgentCatalog.organization_id.is_(None),
                    AgentCatalog.model_name == f"claude-priced-{org_id.hex[:8]}",
                )
            )
            await session.commit()
        await engine.dispose()


@pytest.fixture
async def usage_env(
    db: None, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[SeededUsageTenant]:
    """Shared typed fixture yielding an isolated org, workspace, catalog row, preset, and sessions."""
    del db
    async with seed_usage_tenant(monkeypatch) as tenant:
        yield tenant
