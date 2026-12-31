"""Tests for tier-based entitlement resolution and enforcement."""

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from typing import Any, cast

import pytest
from sqlalchemy import delete, event
from sqlalchemy.ext.asyncio import AsyncSession
from tracecat_ee.admin.tiers.service import AdminTierService

from tracecat import config
from tracecat.auth.types import PlatformRole, Role
from tracecat.authz.scopes import ADMIN_SCOPES, ORG_ADMIN_SCOPES
from tracecat.db.engine import (
    AuthSession,
    get_async_auth_engine,
    get_async_session_auth_context_manager,
    get_async_session_bypass_rls_context_manager,
)
from tracecat.db.models import Organization, OrganizationTier, Tier
from tracecat.exceptions import EntitlementRequired
from tracecat.tiers import access as tiers_access
from tracecat.tiers import defaults as tier_defaults
from tracecat.tiers.access import (
    invalidate_org_entitlement_cache,
    is_org_entitled,
    require_org_entitlement,
)
from tracecat.tiers.entitlements import (
    Entitlement,
    EntitlementService,
    check_entitlement,
)
from tracecat.tiers.schemas import OrganizationTierUpdate, TierUpdate
from tracecat.tiers.service import TierService

pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture(autouse=True)
def enable_multi_tenant(
    monkeypatch: pytest.MonkeyPatch, session: AsyncSession
) -> Iterator[None]:
    """Run this suite in multi-tenant mode and route entitlement auth lookups to session."""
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


@pytest.fixture
async def test_org(session: AsyncSession) -> Organization:
    """Create an organization for tier entitlement tests."""
    org = Organization(
        id=uuid.uuid4(),
        name=f"Tier Test Org {uuid.uuid4().hex[:8]}",
        slug=f"tier-test-org-{uuid.uuid4().hex[:8]}",
        is_active=True,
    )
    session.add(org)
    await session.commit()
    return org


async def _create_org_tier(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    entitlements: dict[str, bool],
    entitlement_overrides: dict[str, bool] | None = None,
) -> Tier:
    """Create and assign a tier to an organization."""
    tier = Tier(
        display_name=f"Tier {uuid.uuid4().hex[:8]}",
        entitlements=entitlements,
        is_default=False,
        sort_order=0,
        is_active=True,
    )
    session.add(tier)
    await session.flush()

    session.add(
        OrganizationTier(
            organization_id=org_id,
            tier_id=tier.id,
            entitlement_overrides=entitlement_overrides,
        )
    )
    await session.commit()
    return tier


async def _create_default_tier(
    session: AsyncSession,
    *,
    entitlements: dict[str, bool],
) -> Tier:
    """Create an active default tier."""
    tier = Tier(
        display_name=f"Default Tier {uuid.uuid4().hex[:8]}",
        entitlements=entitlements,
        is_default=True,
        sort_order=0,
        is_active=True,
    )
    session.add(tier)
    await session.commit()
    return tier


@pytest.mark.anyio
async def test_specific_tier_entitlements_drive_effective_values(
    session: AsyncSession, test_org: Organization
) -> None:
    """Assigned tier entitlements should directly control effective values."""
    await _create_org_tier(
        session,
        test_org.id,
        entitlements={
            "case_addons": True,
            "agent_addons": False,
            "workspace_chat": True,
            "multi_workspace": True,
            "git_sync": True,
        },
    )

    tier_service = TierService(session)
    effective = await tier_service.get_effective_entitlements(test_org.id)

    assert effective.case_addons is True
    assert effective.agent_addons is False
    assert effective.workspace_chat is True
    assert effective.multi_workspace is True
    assert effective.git_sync is True
    assert await is_org_entitled(session, test_org.id, Entitlement.MULTI_WORKSPACE)


@pytest.mark.anyio
async def test_org_entitlement_overrides_take_precedence_over_tier(
    session: AsyncSession, test_org: Organization
) -> None:
    """Per-org entitlement overrides should win over the assigned tier values."""
    await _create_org_tier(
        session,
        test_org.id,
        entitlements={"case_addons": True, "agent_addons": True},
        entitlement_overrides={"case_addons": False, "agent_addons": False},
    )

    tier_service = TierService(session)
    effective = await tier_service.get_effective_entitlements(test_org.id)

    assert effective.case_addons is False
    assert effective.agent_addons is False


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tier_value", "override_value", "expected"),
    [(False, True, True), (True, False, False)],
)
async def test_multi_workspace_overrides_match_effective_entitlement_check(
    session: AsyncSession,
    test_org: Organization,
    tier_value: bool,
    override_value: bool,
    expected: bool,
) -> None:
    """Hosted tier and org override resolution agree for multi-workspace."""
    await _create_org_tier(
        session,
        test_org.id,
        entitlements={"multi_workspace": tier_value},
        entitlement_overrides={"multi_workspace": override_value},
    )

    tier_service = TierService(session)
    effective = await tier_service.get_effective_entitlements(test_org.id)

    assert effective.multi_workspace is expected
    assert (
        await is_org_entitled(session, test_org.id, Entitlement.MULTI_WORKSPACE)
    ) is expected


@pytest.mark.anyio
async def test_org_override_turns_on_agent_channels_preview(
    session: AsyncSession, test_org: Organization
) -> None:
    """An org override enables the preview while its tier leaves it off."""
    await _create_org_tier(
        session,
        test_org.id,
        entitlements={"agent_channels": True},
        entitlement_overrides={"agent_channels_preview": True},
    )

    effective = await TierService(session).get_effective_entitlements(test_org.id)

    assert effective.agent_channels_preview is True
    assert await is_org_entitled(
        session, test_org.id, Entitlement.AGENT_CHANNELS_PREVIEW
    )


@pytest.mark.anyio
async def test_event_queue_is_off_on_a_default_tier_stored_without_it(
    session: AsyncSession, test_org: Organization
) -> None:
    """A default tier saved before the key existed does not grant it."""
    await _create_default_tier(session, entitlements={"trigger_targets": True})

    effective = await TierService(session).get_effective_entitlements(test_org.id)

    assert effective.trigger_targets is True
    assert effective.event_queue is False
    assert not await is_org_entitled(session, test_org.id, Entitlement.EVENT_QUEUE)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        pytest.param(None, False, id="no-overrides"),
        pytest.param({"trigger_targets": True}, False, id="other-override"),
        pytest.param({"event_queue": True}, True, id="override-on"),
        pytest.param({"event_queue": False}, False, id="override-off"),
    ],
)
async def test_event_queue_on_an_assigned_tier_stored_without_it(
    session: AsyncSession,
    test_org: Organization,
    overrides: dict[str, bool] | None,
    expected: bool,
) -> None:
    """Only the organization's own override grants a key its tier lacks."""
    await _create_org_tier(
        session,
        test_org.id,
        entitlements={"trigger_targets": True, "object_triggers": True},
        entitlement_overrides=overrides,
    )

    effective = await TierService(session).get_effective_entitlements(test_org.id)

    assert effective.event_queue is expected
    assert (
        await is_org_entitled(session, test_org.id, Entitlement.EVENT_QUEUE) is expected
    )


@pytest.mark.anyio
async def test_entitlement_check_changes_when_tier_entitlement_is_updated(
    session: AsyncSession, test_org: Organization
) -> None:
    """Changing a tier entitlement should flip entitlement checks for that org."""
    tier = await _create_org_tier(
        session,
        test_org.id,
        entitlements={"case_addons": False},
    )
    entitlement_service = EntitlementService(TierService(session))

    with pytest.raises(EntitlementRequired):
        await entitlement_service.check_entitlement(
            test_org.id, Entitlement.CASE_ADDONS
        )

    tier.entitlements = {**tier.entitlements, "case_addons": True}
    await session.commit()
    invalidate_org_entitlement_cache()

    await entitlement_service.check_entitlement(test_org.id, Entitlement.CASE_ADDONS)


@pytest.mark.anyio
async def test_entitlement_without_org_tier_uses_default_tier(
    session: AsyncSession, test_org: Organization
) -> None:
    """When org tier is missing, entitlement checks use DB default tier."""
    await _create_default_tier(
        session,
        entitlements={"case_addons": True},
    )
    entitlement_service = EntitlementService(TierService(session))

    await entitlement_service.check_entitlement(test_org.id, Entitlement.CASE_ADDONS)


@pytest.mark.anyio
async def test_entitlement_without_org_tier_does_not_use_self_host_defaults(
    session: AsyncSession, test_org: Organization, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Self-host DEFAULT_ENTITLEMENTS must not bypass DB default tier settings."""
    monkeypatch.setattr(
        tier_defaults,
        "DEFAULT_ENTITLEMENTS",
        tier_defaults.DEFAULT_ENTITLEMENTS.model_copy(update={"case_addons": True}),
    )
    await _create_default_tier(
        session,
        entitlements={"case_addons": False},
    )
    entitlement_service = EntitlementService(TierService(session))

    with pytest.raises(EntitlementRequired):
        await entitlement_service.check_entitlement(
            test_org.id, Entitlement.CASE_ADDONS
        )


@pytest.mark.anyio
async def test_single_tenant_effective_values_use_static_defaults(
    session: AsyncSession, test_org: Organization, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Single-tenant mode should return static self-host defaults."""
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    await _create_org_tier(
        session,
        test_org.id,
        entitlements={"case_addons": False, "agent_addons": False},
        entitlement_overrides={"case_addons": False, "agent_addons": False},
    )

    tier_service = TierService(session)
    effective_limits = await tier_service.get_effective_limits(test_org.id)
    effective_entitlements = await tier_service.get_effective_entitlements(test_org.id)

    assert effective_limits.model_dump() == tier_defaults.DEFAULT_LIMITS.model_dump()
    assert (
        effective_entitlements.model_dump()
        == tier_defaults.DEFAULT_ENTITLEMENTS.model_dump()
    )


@pytest.mark.anyio
async def test_single_tenant_entitlement_check_uses_static_defaults(
    session: AsyncSession, test_org: Organization, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Single-tenant entitlement checks should not require DB tier rows."""
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    entitlement_service = EntitlementService(TierService(session))

    await entitlement_service.check_entitlement(test_org.id, Entitlement.CASE_ADDONS)


@pytest.mark.anyio
@pytest.mark.parametrize("evict_all", [False, True])
async def test_invalidation_during_cached_load_is_not_stored(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    evict_all: bool,
) -> None:
    """A load that an invalidation overtakes answers its waiter but is not cached.

    The replacement load starts before the overtaken one finishes, so both
    loads' completion callbacks overlap on the same key.
    """
    org_id = uuid.uuid4()
    releases = [asyncio.Event(), asyncio.Event()]
    results = [frozenset[str](), frozenset({Entitlement.FORMS.value})]
    loads: list[uuid.UUID] = []

    async def _resolve(_session: Any, resolved_org_id: uuid.UUID) -> frozenset[str]:
        load = len(loads)
        loads.append(resolved_org_id)
        await releases[load].wait()
        return results[load]

    async def _wait_for_loads(count: int) -> None:
        # Fail instead of hanging if a call is served from cache without loading.
        async with asyncio.timeout(5):
            while len(loads) < count:
                await asyncio.sleep(0)

    monkeypatch.setattr(tiers_access, "_resolve_org_entitlements", _resolve)

    first = asyncio.create_task(
        is_org_entitled(session, org_id, Entitlement.FORMS, use_cache=True)
    )
    await _wait_for_loads(1)
    invalidate_org_entitlement_cache(None if evict_all else org_id)
    second = asyncio.create_task(
        is_org_entitled(session, org_id, Entitlement.FORMS, use_cache=True)
    )
    await _wait_for_loads(2)

    releases[0].set()
    assert await first is False
    releases[1].set()
    assert await second is True
    # The replacement load is cached; the overtaken one never was.
    assert (
        await is_org_entitled(session, org_id, Entitlement.FORMS, use_cache=True)
        is True
    )
    assert len(loads) == 2


@pytest.mark.anyio
async def test_cached_entitlements_expire_after_ttl(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cached entry is evicted after the TTL, so the next check reloads."""
    org_id = uuid.uuid4()
    loads: list[uuid.UUID] = []

    async def _resolve(_session: Any, resolved_org_id: uuid.UUID) -> frozenset[str]:
        loads.append(resolved_org_id)
        return frozenset({Entitlement.FORMS.value})

    monkeypatch.setattr(tiers_access, "_resolve_org_entitlements", _resolve)

    # Capture the expiry timer instead of waiting 30 s for it.
    loop = asyncio.get_running_loop()
    real_call_later = loop.call_later
    expiries: list[tuple[float, Callable[..., object], tuple[object, ...]]] = []

    def _call_later(
        delay: float, callback: Callable[..., object], *args: object, **_: object
    ) -> asyncio.TimerHandle:
        expiries.append((delay, callback, args))
        # A real no-op timer from this loop, so cache teardown can cancel it on
        # any loop implementation (uvloop does not accept foreign handles).
        return real_call_later(delay, lambda: None)

    monkeypatch.setattr(loop, "call_later", _call_later)

    assert await is_org_entitled(session, org_id, Entitlement.FORMS, use_cache=True)
    assert await is_org_entitled(session, org_id, Entitlement.FORMS, use_cache=True)
    assert len(loads) == 1

    [(delay, expire, args)] = expiries
    assert delay == tiers_access.ENTITLEMENT_CACHE_TTL_SECONDS
    expire(*args)

    assert await is_org_entitled(session, org_id, Entitlement.FORMS, use_cache=True)
    assert len(loads) == 2


@pytest.mark.anyio
async def test_is_org_entitled_caches_and_isolates_tenants_on_same_pod(
    session: AsyncSession,
) -> None:
    """Two orgs with different tiers/overrides on one pod never leak cached entitlements."""
    org_a = Organization(
        id=uuid.uuid4(),
        name=f"Tenant A {uuid.uuid4().hex[:8]}",
        slug=f"tenant-a-{uuid.uuid4().hex[:8]}",
        is_active=True,
    )
    org_b = Organization(
        id=uuid.uuid4(),
        name=f"Tenant B {uuid.uuid4().hex[:8]}",
        slug=f"tenant-b-{uuid.uuid4().hex[:8]}",
        is_active=True,
    )
    session.add_all([org_a, org_b])
    await session.commit()

    tier_a = await _create_org_tier(
        session,
        org_a.id,
        entitlements={"case_addons": True, "forms": True},
        entitlement_overrides={"forms": False},
    )
    await _create_org_tier(
        session,
        org_b.id,
        entitlements={"case_addons": False, "forms": True},
        entitlement_overrides={"tunnels": True},
    )

    org_a_id = org_a.id
    org_b_id = org_b.id
    tier_a_id = tier_a.id
    tier_a_name = tier_a.display_name

    statements: list[str] = []

    def _on_execute(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _params: Any,
        _ctx: Any,
        _execmany: bool,
    ) -> None:
        if "organization_tier" in statement or "FROM tier" in statement:
            statements.append(statement)

    sync_conn = await session.connection()
    assert sync_conn.sync_connection is not None
    sync_engine = sync_conn.sync_connection.engine
    event.listen(sync_engine, "before_cursor_execute", _on_execute)
    try:
        # Cold misses load each org independently when caching is enabled.
        assert (
            await is_org_entitled(
                session, org_a_id, Entitlement.CASE_ADDONS, use_cache=True
            )
            is True
        )
        assert (
            await is_org_entitled(session, org_a_id, Entitlement.FORMS, use_cache=True)
            is False
        )
        assert (
            await is_org_entitled(
                session, org_a_id, Entitlement.TUNNELS, use_cache=True
            )
            is False
        )

        assert (
            await is_org_entitled(
                session, org_b_id, Entitlement.CASE_ADDONS, use_cache=True
            )
            is False
        )
        assert (
            await is_org_entitled(session, org_b_id, Entitlement.FORMS, use_cache=True)
            is True
        )
        assert (
            await is_org_entitled(
                session, org_b_id, Entitlement.TUNNELS, use_cache=True
            )
            is True
        )
        assert len(statements) == 2

        # Warm hits (including opt-in cached require_org_entitlement) run zero DB
        # queries and preserve strict tenant isolation.
        statements.clear()
        await require_org_entitlement(
            session, org_a_id, Entitlement.CASE_ADDONS, use_cache=True
        )
        with pytest.raises(EntitlementRequired):
            await require_org_entitlement(
                session, org_a_id, Entitlement.FORMS, use_cache=True
            )
        assert (
            await is_org_entitled(
                session, org_a_id, Entitlement.TUNNELS, use_cache=True
            )
            is False
        )
        with pytest.raises(EntitlementRequired):
            await require_org_entitlement(
                session, org_b_id, Entitlement.CASE_ADDONS, use_cache=True
            )
        await require_org_entitlement(
            session, org_b_id, Entitlement.FORMS, use_cache=True
        )
        await require_org_entitlement(
            session, org_b_id, Entitlement.TUNNELS, use_cache=True
        )
        assert statements == []

        # Per-org update via AdminTierService invalidates org A without affecting org B.
        admin_role = cast(
            PlatformRole,
            Role(
                type="user",
                user_id=uuid.uuid4(),
                organization_id=org_a_id,
                service_id="tracecat-api",
                scopes=ADMIN_SCOPES | ORG_ADMIN_SCOPES,
            ),
        )
        admin_service = AdminTierService(session, admin_role)
        await admin_service.update_org_tier(
            org_a_id,
            OrganizationTierUpdate(entitlement_overrides={"forms": True}),
        )

        # Org A was evicted (1 fresh load reflects the committed override);
        # Org B stays warm & unchanged (0 additional queries).
        statements.clear()
        assert (
            await is_org_entitled(session, org_a_id, Entitlement.FORMS, use_cache=True)
            is True
        )
        assert len(statements) == 1
        assert (
            await is_org_entitled(
                session, org_b_id, Entitlement.CASE_ADDONS, use_cache=True
            )
            is False
        )
        assert (
            await is_org_entitled(
                session, org_b_id, Entitlement.TUNNELS, use_cache=True
            )
            is True
        )
        assert len(statements) == 1

        # Explicit per-org invalidation evicts only org A, leaving org B cached.
        statements.clear()
        invalidate_org_entitlement_cache(org_a_id)
        assert (
            await is_org_entitled(session, org_a_id, Entitlement.FORMS, use_cache=True)
            is True
        )
        assert len(statements) == 1
        assert (
            await is_org_entitled(
                session, org_b_id, Entitlement.TUNNELS, use_cache=True
            )
            is True
        )
        assert len(statements) == 1

        # Shared tier update invalidates globally so org A sees the updated tier flag.
        await admin_service.update_tier(
            tier_a_id,
            TierUpdate(
                display_name=tier_a_name,
                entitlements={"case_addons": False, "forms": True},
            ),
        )
        assert (
            await is_org_entitled(
                session, org_a_id, Entitlement.CASE_ADDONS, use_cache=True
            )
            is False
        )
        assert (
            await is_org_entitled(session, org_b_id, Entitlement.FORMS, use_cache=True)
            is True
        )

    finally:
        event.remove(sync_engine, "before_cursor_execute", _on_execute)


@pytest.mark.anyio
async def test_is_org_entitled_cache_loads_via_auth_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cold cached lookup loads through the real auth pool; warm hits run no queries."""
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", True)
    # Restore real auth-pool context manager (undoing autouse savepoint patch).
    monkeypatch.setattr(
        tiers_access,
        "get_async_session_auth_context_manager",
        get_async_session_auth_context_manager,
    )
    invalidate_org_entitlement_cache()

    org_id = uuid.uuid4()
    tier_id: uuid.UUID | None = None
    async with get_async_session_bypass_rls_context_manager() as db:
        db.add(
            Organization(
                id=org_id,
                name=f"AuthPool Tier Org {uuid.uuid4().hex[:8]}",
                slug=f"authpool-tier-{uuid.uuid4().hex[:8]}",
                is_active=True,
            )
        )
        tier = Tier(
            display_name=f"AuthPool Tier {uuid.uuid4().hex[:8]}",
            entitlements={"service_accounts": True, "forms": False},
            is_default=False,
            sort_order=0,
            is_active=True,
        )
        db.add(tier)
        await db.flush()
        tier_id = tier.id
        db.add(OrganizationTier(organization_id=org_id, tier_id=tier.id))
        await db.commit()

    auth_engine = get_async_auth_engine()
    queries: list[str] = []

    def _on_execute(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _params: Any,
        _ctx: Any,
        _execmany: bool,
    ) -> None:
        if "organization_tier" in statement or "FROM tier" in statement:
            queries.append(statement)

    event.listen(auth_engine.sync_engine, "before_cursor_execute", _on_execute)
    try:
        async with get_async_session_bypass_rls_context_manager() as main_session:
            assert (
                await is_org_entitled(
                    main_session, org_id, Entitlement.SERVICE_ACCOUNTS, use_cache=True
                )
                is True
            )
            assert len(queries) == 1

            # Warm hit runs 0 DB queries.
            await require_org_entitlement(
                main_session, org_id, Entitlement.SERVICE_ACCOUNTS, use_cache=True
            )
            assert len(queries) == 1

        # Default is_org_entitled() and require_org_entitlement() (use_cache=False)
        # read live committed state even when a stale denial exists in cache, so
        # mutations, restrictions, and durable workers never fail on stale denials.
        async with get_async_session_bypass_rls_context_manager() as main_session:
            assert (
                await is_org_entitled(
                    main_session, org_id, Entitlement.FORMS, use_cache=True
                )
                is False
            )
            await main_session.execute(
                delete(OrganizationTier).where(
                    OrganizationTier.organization_id == org_id
                )
            )
            assert tier_id is not None
            main_session.add(
                OrganizationTier(
                    organization_id=org_id,
                    tier_id=tier_id,
                    entitlement_overrides={"forms": True},
                )
            )
            await main_session.commit()
            # Opt-in cached call returns stale False until invalidation/TTL...
            assert (
                await is_org_entitled(
                    main_session, org_id, Entitlement.FORMS, use_cache=True
                )
                is False
            )
            # ...while default is_org_entitled(), require_org_entitlement(), and
            # check_entitlement() for internal service/executor roles read the
            # live committed True immediately.
            assert (
                await is_org_entitled(main_session, org_id, Entitlement.FORMS) is True
            )
            await require_org_entitlement(main_session, org_id, Entitlement.FORMS)
            executor_role = Role(
                type="service",
                service_id="tracecat-executor",
                organization_id=org_id,
                workspace_id=uuid.uuid4(),
            )
            await check_entitlement(main_session, executor_role, Entitlement.FORMS)
            user_role = Role(
                type="user",
                user_id=uuid.uuid4(),
                service_id="tracecat-api",
                organization_id=org_id,
            )
            with pytest.raises(EntitlementRequired):
                await check_entitlement(main_session, user_role, Entitlement.FORMS)
    finally:
        event.remove(auth_engine.sync_engine, "before_cursor_execute", _on_execute)
        invalidate_org_entitlement_cache()
        async with get_async_session_bypass_rls_context_manager() as db:
            await db.execute(
                delete(OrganizationTier).where(
                    OrganizationTier.organization_id == org_id
                )
            )
            if tier_id is not None:
                await db.execute(delete(Tier).where(Tier.id == tier_id))
            await db.execute(delete(Organization).where(Organization.id == org_id))
            await db.commit()
