from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from tracecat_ee.admin.tiers.service import AdminTierService

from tracecat import config
from tracecat.auth.types import PlatformRole, Role
from tracecat.authz.scopes import ADMIN_SCOPES, ORG_ADMIN_SCOPES
from tracecat.contexts import ctx_role
from tracecat.db.engine import AuthSession
from tracecat.db.models import Organization, Tier
from tracecat.tiers.access import invalidate_org_entitlement_cache
from tracecat.tiers.schemas import OrganizationTierUpdate, TierUpdate

pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture
def test_admin_role(mock_org_id: uuid.UUID) -> Iterator[Role]:
    """Provide admin context without provisioning an unrelated workspace.

    These tests configure their own tiers, including an absent default tier.
    Workspace provisioning would require those tiers before each test runs.
    """
    role = Role(
        type="user",
        user_id=mock_org_id,
        organization_id=mock_org_id,
        service_id="tracecat-runner",
        scopes=ADMIN_SCOPES | ORG_ADMIN_SCOPES,
    )
    token = ctx_role.set(role)
    try:
        yield role
    finally:
        ctx_role.reset(token)


@pytest.fixture(autouse=True)
def enable_multi_tenant(
    monkeypatch: pytest.MonkeyPatch, session: AsyncSession
) -> Iterator[None]:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", True)

    @asynccontextmanager
    async def _auth_session_cm() -> AsyncIterator[AuthSession]:
        yield AuthSession(session)

    monkeypatch.setattr(
        "tracecat.tiers.access.get_async_session_auth_context_manager",
        _auth_session_cm,
    )
    invalidate_org_entitlement_cache()
    try:
        yield
    finally:
        invalidate_org_entitlement_cache()


def _tier(*, is_default: bool) -> Tier:
    return Tier(
        display_name=f"Tier {uuid.uuid4().hex[:8]}",
        max_concurrent_workflows=None,
        max_action_executions_per_workflow=None,
        max_concurrent_actions=None,
        api_rate_limit=None,
        api_burst_capacity=None,
        entitlements={},
        is_default=is_default,
        sort_order=0,
        is_active=True,
    )


def _org(org_id: uuid.UUID | None = None) -> Organization:
    return Organization(
        id=org_id or uuid.uuid4(),
        name=f"Org {uuid.uuid4().hex[:8]}",
        slug=f"org-{uuid.uuid4().hex[:8]}",
        is_active=True,
    )


@pytest.fixture
async def seeded_org(
    session: AsyncSession, test_admin_role: Role
) -> tuple[uuid.UUID, AdminTierService]:
    """The admin role's org plus an active default tier."""
    org_id = test_admin_role.organization_id
    assert org_id is not None
    session.add_all([_org(org_id), _tier(is_default=True)])
    await session.commit()
    return org_id, AdminTierService(session, cast(PlatformRole, test_admin_role))


@pytest.mark.anyio
async def test_update_org_tier_sets_limit_override(
    seeded_org: tuple[uuid.UUID, AdminTierService],
) -> None:
    org_id, service = seeded_org

    result = await service.update_org_tier(
        org_id,
        OrganizationTierUpdate(max_concurrent_actions=4),
    )

    assert result.max_concurrent_actions == 4


@pytest.mark.anyio
async def test_update_org_tier_completes_in_single_tenant_mode(
    seeded_org: tuple[uuid.UUID, AdminTierService],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    org_id, service = seeded_org

    result = await service.update_org_tier(
        org_id,
        OrganizationTierUpdate(max_concurrent_actions=4),
    )

    assert result.organization_id == org_id
    assert result.max_concurrent_actions == 4


@pytest.mark.anyio
async def test_update_tier_explicit_null_clears_limit(
    session: AsyncSession,
    test_admin_role: Role,
) -> None:
    tier = _tier(is_default=False)
    tier.max_concurrent_workflows = 5
    session.add(tier)
    await session.commit()

    service = AdminTierService(session, cast(PlatformRole, test_admin_role))

    result = await service.update_tier(
        tier.id,
        TierUpdate(
            display_name=tier.display_name,
            max_concurrent_workflows=None,
        ),
    )

    assert result.max_concurrent_workflows is None

    await session.refresh(tier)
    assert tier.max_concurrent_workflows is None


@pytest.mark.anyio
async def test_update_tier_clears_sole_default(
    session: AsyncSession,
    test_admin_role: Role,
) -> None:
    org_id = test_admin_role.organization_id
    assert org_id is not None
    org = _org(org_id)
    default_tier = _tier(is_default=True)
    default_tier.entitlements = {"case_addons": True}
    session.add_all([org, default_tier])
    await session.commit()

    service = AdminTierService(session, cast(PlatformRole, test_admin_role))

    result = await service.update_tier(
        default_tier.id,
        TierUpdate(
            display_name=default_tier.display_name,
            is_default=False,
        ),
    )

    assert result.is_default is False
