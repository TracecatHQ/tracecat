"""Budget CRUD, validation, author-level isolation, unpriced warnings, and enforced RLS."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Coroutine, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from tests.unit.agent_budget_fixtures import SeededBudgetTenant
from tracecat.agent.access.schemas import WorkspaceAgentModelAccessUpdate
from tracecat.agent.access.service import AgentModelAccessService
from tracecat.agent.common.exceptions import (
    AgentBudgetExceededError,
)
from tracecat.agent.usage import router as usage_router
from tracecat.agent.usage.budget import BudgetedAgent, build_run_budget
from tracecat.agent.usage.budget_service import AgentBudgetService
from tracecat.agent.usage.enums import (
    AgentBudgetAuthorLevel,
    AgentBudgetPeriod,
    AgentBudgetScope,
)
from tracecat.agent.usage.reporting import AgentUsageReportingService
from tracecat.agent.usage.rollup import drain_usage_outbox
from tracecat.agent.usage.schemas import AgentBudgetUpsert
from tracecat.agent.usage.service import record_llm_usage
from tracecat.agent.usage.types import (
    BudgetScopes,
    LLMCallTarget,
    LLMUsage,
    LLMUsageAttribution,
    ModelPrice,
    TokenRates,
)
from tracecat.auth.types import Role
from tracecat.contexts import ctx_role
from tracecat.db.models import (
    AgentBudget,
    AgentPreset,
    AgentSession,
)
from tracecat.exceptions import (
    TracecatAuthorizationError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.pagination import PageParams

pytestmark = pytest.mark.anyio
pytest_plugins = ["tests.unit.agent_budget_fixtures"]


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """No MinIO needed."""
    yield


def test_budget_upsert_validation_invariants() -> None:
    """Pydantic rejects missing caps, non-positive caps, and monthly session caps."""
    scope_id = uuid.uuid4()
    with pytest.raises(ValidationError, match="cap_usd or cap_tokens"):
        AgentBudgetUpsert(scope_type=AgentBudgetScope.ORGANIZATION, scope_id=scope_id)

    with pytest.raises(ValidationError):
        AgentBudgetUpsert(
            scope_type=AgentBudgetScope.ORGANIZATION,
            scope_id=scope_id,
            cap_usd=Decimal("0"),
        )

    with pytest.raises(ValidationError, match="cumulative"):
        AgentBudgetUpsert(
            scope_type=AgentBudgetScope.SESSION,
            scope_id=scope_id,
            period=AgentBudgetPeriod.MONTHLY,
            cap_usd=Decimal("1"),
        )

    # Reject Numeric(20, 10) overflow/sub-scale and BigInteger overflow at validation time.
    with pytest.raises(ValidationError):
        AgentBudgetUpsert(
            scope_type=AgentBudgetScope.ORGANIZATION,
            scope_id=scope_id,
            cap_usd=Decimal("10000000000"),
        )
    with pytest.raises(ValidationError):
        AgentBudgetUpsert(
            scope_type=AgentBudgetScope.ORGANIZATION,
            scope_id=scope_id,
            cap_usd=Decimal("0.00000000001"),
        )
    with pytest.raises(ValidationError):
        AgentBudgetUpsert(
            scope_type=AgentBudgetScope.ORGANIZATION,
            scope_id=scope_id,
            cap_tokens=2**63,
        )


async def test_budget_crud_and_unpriced_model_warnings(
    budget_env: SeededBudgetTenant,
) -> None:
    """Creating a USD budget or enabling an unpriced model under one emits warnings."""
    sessions = budget_env.sessions
    org_id = budget_env.org_id
    ws1_id = budget_env.ws1_id
    ws2_id = budget_env.ws2_id
    priced_id = budget_env.priced_catalog_id
    unpriced_id = budget_env.unpriced_catalog_id
    org_admin = budget_env.org_admin
    ws_editor = budget_env.ws_editor

    # Enable both models at org level before creating any budget: no warnings yet.
    async with sessions() as session:
        access_svc = AgentModelAccessService(session=session, role=org_admin)
        priced_access = await access_svc.enable_model(priced_id)
        unpriced_access = await access_svc.enable_model(unpriced_id)
        assert priced_access.unpriced_models == []
        assert unpriced_access.unpriced_models == []

    # Creating an org USD budget warns about the unpriced enabled model.
    async with sessions() as session:
        svc = AgentBudgetService(session=session, role=org_admin)
        res = await svc.upsert_budget(
            AgentBudgetUpsert(
                scope_type=AgentBudgetScope.ORGANIZATION,
                scope_id=org_id,
                period=AgentBudgetPeriod.MONTHLY,
                cap_usd=Decimal("50"),
                cap_tokens=1_000_000,
            )
        )
        await session.commit()
        assert res.budget.cap_usd == Decimal("50")
        assert res.budget.cap_tokens == 1_000_000
        assert [w.catalog_id for w in res.unpriced_models] == [unpriced_id]

    # Workspace model-subset update under an org USD budget also flags the unpriced model.
    async with sessions() as session:
        access_svc = AgentModelAccessService(session=session, role=org_admin)
        ws_access = await access_svc.set_workspace_model_access(
            ws1_id,
            WorkspaceAgentModelAccessUpdate(
                inherit_all=False, catalog_ids=[priced_id, unpriced_id]
            ),
        )
        assert [w.catalog_id for w in ws_access.unpriced_models] == [unpriced_id]

    # Workspace editor without org:settings:update cannot overwrite a workspace budget.
    async with sessions() as session:
        svc = AgentBudgetService(session=session, role=ws_editor)
        with pytest.raises(TracecatAuthorizationError):
            await svc.upsert_budget(
                AgentBudgetUpsert(
                    scope_type=AgentBudgetScope.WORKSPACE,
                    scope_id=ws1_id,
                    cap_tokens=500,
                ),
                workspace_id=ws1_id,
            )

    # Workspace editor without org:settings:read cannot probe org USD budgets on enable.
    async with sessions() as session:
        svc = AgentBudgetService(session=session, role=ws_editor)
        assert (
            await svc.find_unpriced_models_for_enable(
                [unpriced_id], workspace_id=ws1_id
            )
            == []
        )

    # Token-only budget on workspace (by org admin via org path) emits zero warnings.
    async with sessions() as session:
        svc = AgentBudgetService(session=session, role=org_admin)
        with pytest.raises(TracecatAuthorizationError):
            await svc.upsert_budget(
                AgentBudgetUpsert(
                    scope_type=AgentBudgetScope.WORKSPACE,
                    scope_id=ws1_id,
                    period=AgentBudgetPeriod.CUMULATIVE,
                    cap_tokens=10_000,
                ),
                workspace_id=ws1_id,
            )
        ws_res = await svc.upsert_budget(
            AgentBudgetUpsert(
                scope_type=AgentBudgetScope.WORKSPACE,
                scope_id=ws1_id,
                period=AgentBudgetPeriod.CUMULATIVE,
                cap_tokens=10_000,
            ),
        )
        await session.commit()
        assert ws_res.unpriced_models == []
        assert ws_res.budget.author_level is AgentBudgetAuthorLevel.ORG

    # Workspace editor CAN set a workspace-level preset budget and list budgets with pagination metadata.
    preset_id = budget_env.preset_id
    async with sessions() as session:
        svc = AgentBudgetService(session=session, role=ws_editor)
        preset_res = await svc.upsert_budget(
            AgentBudgetUpsert(
                scope_type=AgentBudgetScope.AGENT_PRESET,
                scope_id=preset_id,
                period=AgentBudgetPeriod.MONTHLY,
                cap_tokens=5_000,
            ),
            workspace_id=ws1_id,
        )
        await session.commit()
        assert preset_res.unpriced_models == []
        assert preset_res.budget.author_level is AgentBudgetAuthorLevel.WORKSPACE

        page1 = await svc.list_budgets(workspace_id=ws1_id, page=PageParams(limit=1))
        assert len(page1.items) == 1
        assert page1.has_more is True
        assert page1.next_cursor is not None
        assert page1.has_previous is False

        page2 = await svc.list_budgets(
            workspace_id=ws1_id,
            page=PageParams(limit=1, cursor=page1.next_cursor),
        )
        assert len(page2.items) == 1
        assert page2.has_previous is True
        assert page2.prev_cursor is not None

    # DB CHECK constraints reject workspace-scoped budgets with NULL workspace_id
    # and reject author_level='workspace' on organization/credential/workspace scopes.
    async with sessions() as session:
        session.add(
            AgentBudget(
                organization_id=org_id,
                workspace_id=None,
                scope_type=AgentBudgetScope.WORKSPACE.value,
                scope_id=ws2_id,
                period=AgentBudgetPeriod.MONTHLY.value,
                author_level=AgentBudgetAuthorLevel.ORG.value,
                cap_tokens=100,
            )
        )
        with pytest.raises(IntegrityError):
            await session.flush()
        await session.rollback()

        for bad_scope, bad_scope_id, bad_ws in (
            (AgentBudgetScope.ORGANIZATION, org_id, None),
            (AgentBudgetScope.CREDENTIAL, uuid.uuid4(), None),
            (AgentBudgetScope.WORKSPACE, ws2_id, ws2_id),
        ):
            session.add(
                AgentBudget(
                    organization_id=org_id,
                    workspace_id=bad_ws,
                    scope_type=bad_scope.value,
                    scope_id=bad_scope_id,
                    period=AgentBudgetPeriod.MONTHLY.value,
                    author_level=AgentBudgetAuthorLevel.WORKSPACE.value,
                    cap_tokens=100,
                )
            )
            with pytest.raises(IntegrityError):
                await session.flush()
            await session.rollback()


async def test_budget_upsert_rejects_child_session_and_unknown_credential(
    budget_env: SeededBudgetTenant,
) -> None:
    """Budgets that can never apply (child sessions, nonexistent credentials) are rejected."""
    sessions = budget_env.sessions
    child_session_id = budget_env.child_session_id
    ws1_id = budget_env.ws1_id
    org_admin = budget_env.org_admin

    async with sessions() as session:
        svc = AgentBudgetService(session=session, role=org_admin)
        with pytest.raises(TracecatValidationError, match="root sessions"):
            await svc.upsert_budget(
                AgentBudgetUpsert(
                    scope_type=AgentBudgetScope.SESSION,
                    scope_id=child_session_id,
                    period=AgentBudgetPeriod.CUMULATIVE,
                    cap_usd=Decimal("5.00"),
                ),
                workspace_id=ws1_id,
            )

        with pytest.raises(TracecatNotFoundError, match="Provider credential"):
            await svc.upsert_budget(
                AgentBudgetUpsert(
                    scope_type=AgentBudgetScope.CREDENTIAL,
                    scope_id=uuid.uuid4(),
                    period=AgentBudgetPeriod.MONTHLY,
                    cap_usd=Decimal("5.00"),
                )
            )


async def test_author_level_isolation_routes_and_mcp(
    budget_env: SeededBudgetTenant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Workspace roles cannot overwrite, disable, or delete org-level preset budgets via REST or MCP."""
    sessions = budget_env.sessions
    ws1_id = budget_env.ws1_id
    preset_id = budget_env.preset_id
    org_admin = budget_env.org_admin
    ws_editor = budget_env.ws_editor

    # 1) Org admin creates an org-level preset budget ($5.00 monthly) via org route.
    async with sessions() as session:
        tok = ctx_role.set(org_admin)
        try:
            org_created = await usage_router.upsert_organization_agent_budget(
                role=org_admin,
                session=session,
                params=AgentBudgetUpsert(
                    scope_type=AgentBudgetScope.AGENT_PRESET,
                    scope_id=preset_id,
                    period=AgentBudgetPeriod.MONTHLY,
                    cap_usd=Decimal("5.00"),
                ),
            )
        finally:
            ctx_role.reset(tok)
    assert org_created.budget.author_level is AgentBudgetAuthorLevel.ORG
    org_budget_id = org_created.budget.id

    # 2) Workspace editor trying to raise, disable, or delete touches only a workspace-level row.
    async with sessions() as session:
        tok = ctx_role.set(ws_editor)
        try:
            ws_created = await usage_router.upsert_workspace_agent_budget(
                workspace_id=ws1_id,
                role=ws_editor,
                session=session,
                params=AgentBudgetUpsert(
                    scope_type=AgentBudgetScope.AGENT_PRESET,
                    scope_id=preset_id,
                    period=AgentBudgetPeriod.MONTHLY,
                    cap_usd=Decimal("500.00"),
                ),
            )
            assert ws_created.budget.author_level is AgentBudgetAuthorLevel.WORKSPACE
            assert ws_created.budget.id != org_budget_id

            ws_disabled = await usage_router.upsert_workspace_agent_budget(
                workspace_id=ws1_id,
                role=ws_editor,
                session=session,
                params=AgentBudgetUpsert(
                    scope_type=AgentBudgetScope.AGENT_PRESET,
                    scope_id=preset_id,
                    period=AgentBudgetPeriod.MONTHLY,
                    cap_usd=Decimal("500.00"),
                    enabled=False,
                ),
            )
            assert ws_disabled.budget.id == ws_created.budget.id
            assert ws_disabled.budget.enabled is False

            with pytest.raises(HTTPException) as exc_info:
                await usage_router.delete_workspace_agent_budget(
                    workspace_id=ws1_id,
                    budget_id=org_budget_id,
                    role=ws_editor,
                    session=session,
                )
            assert exc_info.value.status_code == 404
        finally:
            ctx_role.reset(tok)

    # 3) Org route cannot delete the workspace-level row (404); org row stays intact at $5.00.
    async with sessions() as session:
        tok = ctx_role.set(org_admin)
        try:
            with pytest.raises(HTTPException) as org_del_exc:
                await usage_router.delete_organization_agent_budget(
                    budget_id=ws_created.budget.id,
                    role=org_admin,
                    session=session,
                )
            assert org_del_exc.value.status_code == 404
            org_still = await usage_router.get_organization_agent_budget(
                budget_id=org_budget_id, role=org_admin, session=session
            )
            assert org_still.cap_usd == Decimal("5.00")
            assert org_still.enabled is True
            assert org_still.author_level is AgentBudgetAuthorLevel.ORG
        finally:
            ctx_role.reset(tok)

    # 4) MCP set_agent_budget(..., workspace_id=ws1_id) updates only the workspace-level row.
    import tracecat.mcp.auth as mcp_auth

    monkeypatch.setattr(mcp_auth, "create_mcp_auth", lambda: None)
    from tracecat.mcp import server as mcp_server

    async def _fake_ws_role(_ws: uuid.UUID) -> tuple[uuid.UUID, Role]:
        return ws1_id, ws_editor

    monkeypatch.setattr(mcp_server, "_resolve_workspace_role", _fake_ws_role)
    set_budget_tool = cast(
        Callable[..., Coroutine[Any, Any, Any]], mcp_server.set_agent_budget
    )
    mcp_res = await set_budget_tool(
        scope_type=AgentBudgetScope.AGENT_PRESET,
        scope_id=preset_id,
        period=AgentBudgetPeriod.MONTHLY,
        cap_usd=Decimal("2.00"),
        enabled=True,
        workspace_id=ws1_id,
    )
    assert mcp_res.budget.author_level is AgentBudgetAuthorLevel.WORKSPACE
    assert mcp_res.budget.id == ws_created.budget.id

    # 5) Workspace editor can delete its own workspace-level row while org row stays intact.
    async with sessions() as session:
        tok = ctx_role.set(ws_editor)
        try:
            await usage_router.delete_workspace_agent_budget(
                workspace_id=ws1_id,
                budget_id=ws_created.budget.id,
                role=ws_editor,
                session=session,
            )
        finally:
            ctx_role.reset(tok)
        listed = await AgentBudgetService(session=session, role=org_admin).list_budgets(
            workspace_id=ws1_id, scope_type=AgentBudgetScope.AGENT_PRESET
        )
        assert [(b.id, b.author_level) for b in listed.items] == [
            (org_budget_id, AgentBudgetAuthorLevel.ORG)
        ]


@pytest.mark.parametrize(
    (
        "org_cap_usd",
        "org_cap_tokens",
        "ws_cap_usd",
        "ws_cap_tokens",
        "soft_tokens",
        "hard_delta_tokens",
        "expected_status",
        "hard_match",
    ),
    [
        pytest.param(
            Decimal("5.00"),
            None,
            Decimal("2.00"),
            None,
            2000,
            250,
            "$2.00",
            "USD",
            id="workspace-tighter",
        ),
        pytest.param(
            Decimal("1.00"),
            None,
            Decimal("2.00"),
            None,
            1000,
            150,
            "$1.00",
            "USD",
            id="org-tighter",
        ),
        pytest.param(
            Decimal("10.00"),
            None,
            None,
            500,
            500,
            100,
            "500 tokens",
            "token",
            id="mixed-units",
        ),
    ],
)
async def test_author_level_dual_cap_enforcement(
    budget_env: SeededBudgetTenant,
    org_cap_usd: Decimal | None,
    org_cap_tokens: int | None,
    ws_cap_usd: Decimal | None,
    ws_cap_tokens: int | None,
    soft_tokens: int,
    hard_delta_tokens: int,
    expected_status: str,
    hard_match: str,
) -> None:
    """When org and workspace rows coexist on the same preset, whichever cap hits first stops the run."""
    sessions = budget_env.sessions
    org_id = budget_env.org_id
    ws1_id = budget_env.ws1_id
    priced_id = budget_env.priced_catalog_id
    preset_id = budget_env.preset_id
    root_session_id = budget_env.root_session_id
    org_admin = budget_env.org_admin
    ws_editor = budget_env.ws_editor

    scopes = BudgetScopes.resolve(
        organization_id=org_id,
        workspace_id=ws1_id,
        session_id=root_session_id,
        root_session_id=root_session_id,
        root_preset_id=preset_id,
    )
    price = ModelPrice(
        model_provider="anthropic",
        rates=TokenRates(
            input_cost_per_token=0.001,
            output_cost_per_token=0.002,
            cache_read_input_token_cost=0.001,
            cache_creation_input_token_cost=0.001,
        ),
    )
    async with sessions() as session:
        await AgentBudgetService(session=session, role=org_admin).upsert_budget(
            AgentBudgetUpsert(
                scope_type=AgentBudgetScope.AGENT_PRESET,
                scope_id=preset_id,
                period=AgentBudgetPeriod.MONTHLY,
                cap_usd=org_cap_usd,
                cap_tokens=org_cap_tokens,
            )
        )
        await AgentBudgetService(session=session, role=ws_editor).upsert_budget(
            AgentBudgetUpsert(
                scope_type=AgentBudgetScope.AGENT_PRESET,
                scope_id=preset_id,
                period=AgentBudgetPeriod.MONTHLY,
                cap_usd=ws_cap_usd,
                cap_tokens=ws_cap_tokens,
            ),
            workspace_id=ws1_id,
        )
        await session.commit()
        caps = await AgentBudgetService(
            session=session, role=org_admin
        ).resolve_effective_budgets(scopes)

    assert len(caps) == 2
    rb = build_run_budget(
        caps,
        root_model="claude-priced",
        agents={"claude-priced": BudgetedAgent("claude-priced", priced_id)},
        prices={priced_id: price},
    )
    assert rb is not None
    rb.record("claude-priced", LLMUsage(input_tokens=soft_tokens, output_tokens=0))
    assert rb.is_soft_exhausted is True
    assert expected_status in rb.status()
    rb.record(
        "claude-priced", LLMUsage(input_tokens=hard_delta_tokens, output_tokens=0)
    )
    with pytest.raises(AgentBudgetExceededError, match=hard_match):
        rb.check_can_call("claude-priced")


async def test_gateway_budget_cache_skips_db_for_orgs_without_budgets(
    budget_env: SeededBudgetTenant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Negative budget cache is workspace-scoped to match RLS and skips DB for uncapped workspaces."""
    from litellm.proxy.proxy_server import ProxyException

    from tracecat.agent import gateway as gateway_mod

    sessions = budget_env.sessions
    org_id = budget_env.org_id
    ws1_id = budget_env.ws1_id
    ws2_id = budget_env.ws2_id
    org_admin = budget_env.org_admin
    priced_id = budget_env.priced_catalog_id
    unpriced_id = budget_env.unpriced_catalog_id

    # Create a USD budget only in ws2; ws1 has no visible enabled budgets under RLS.
    async with sessions() as session:
        await AgentBudgetService(session=session, role=org_admin).upsert_budget(
            AgentBudgetUpsert(
                scope_type=AgentBudgetScope.WORKSPACE,
                scope_id=ws2_id,
                period=AgentBudgetPeriod.MONTHLY,
                cap_usd=Decimal("10.00"),
            )
        )
        await session.commit()

    await gateway_mod._org_has_budget_cache.clear()
    ws1_scopes = BudgetScopes.resolve(
        organization_id=org_id, workspace_id=ws1_id, session_id=uuid.uuid4()
    )
    ws2_scopes = BudgetScopes.resolve(
        organization_id=org_id, workspace_id=ws2_id, session_id=uuid.uuid4()
    )

    # First call in ws1 sees no visible budgets and caches False only for (org, ws1).
    await gateway_mod.enforce_gateway_budget(ws1_scopes, catalog_id=priced_id)
    assert await gateway_mod._org_has_budget_cache.get(f"{org_id}:{ws1_id}") is False

    # ws2 must NOT inherit ws1's negative cache entry: it queries DB and rejects unpriced under USD cap.
    with pytest.raises(ProxyException) as exc_info:
        await gateway_mod.enforce_gateway_budget(ws2_scopes, catalog_id=unpriced_id)
    assert exc_info.value.type == "model_unpriced"
    assert await gateway_mod._org_has_budget_cache.get(f"{org_id}:{ws2_id}") is True

    # Second call in ws1 hits the cache and never opens a DB session.
    def _boom(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("DB session should not open when workspace has no budgets")

    monkeypatch.setattr(AgentBudgetService, "with_session", _boom)
    await gateway_mod.enforce_gateway_budget(ws1_scopes, catalog_id=priced_id)


async def test_org_level_budget_and_usage_work_under_enforced_rls(
    budget_env: SeededBudgetTenant,
) -> None:
    """Org admins without workspace context resolve presets/sessions under enforced RLS without leaking bypass."""
    from tracecat.db.rls import (
        RLS_BYPASS_OFF,
        RLS_VAR_BYPASS,
        set_rls_context_from_role,
    )
    from tracecat.db.tenant_rls import (
        disable_agent_catalog_table_rls,
        disable_org_optional_workspace_table_rls,
        disable_workspace_special_rls,
        disable_workspace_table_rls,
        enable_agent_catalog_table_rls,
        enable_org_optional_workspace_table_rls,
        enable_workspace_special_rls,
        enable_workspace_table_rls,
    )

    sessions = budget_env.sessions
    org_id = budget_env.org_id
    ws1_id = budget_env.ws1_id
    preset_id = budget_env.preset_id
    unpriced_id = budget_env.unpriced_catalog_id
    root_session_id = budget_env.root_session_id
    child_session_id = budget_env.child_session_id
    org_admin = budget_env.org_admin
    org_admin = org_admin.model_copy(update={"workspace_id": None})

    # Seed one usage call so get_organization_usage() exercises by_preset name resolution,
    # and attach the unpriced model to the preset so _unpriced_models_in_scope() reads AgentPreset.
    async with sessions() as session:
        await session.execute(
            sa.update(AgentPreset)
            .where(AgentPreset.id == preset_id)
            .values(catalog_id=unpriced_id)
        )
        await session.commit()
    await record_llm_usage(
        LLMUsageAttribution(
            session_id=root_session_id,
            workspace_id=ws1_id,
            organization_id=org_id,
            agent_preset_id=preset_id,
            root_session_id=root_session_id,
            root_preset_id=preset_id,
        ),
        service_id="tracecat-llm-gateway",
        target=LLMCallTarget(
            model_provider="anthropic",
            model_name="claude-unpriced",
            catalog_id=unpriced_id,
        ),
        usage=LLMUsage(input_tokens=10, output_tokens=5),
        call_id=uuid.uuid4(),
        created_at=datetime.now(UTC),
    )
    await drain_usage_outbox()

    db_role = f"rls_budget_test_{uuid.uuid4().hex[:12]}"
    rls_tables = (
        ("workspace", enable_workspace_special_rls(), disable_workspace_special_rls()),
        (
            "agent_preset",
            enable_workspace_table_rls("agent_preset"),
            disable_workspace_table_rls("agent_preset"),
        ),
        (
            "agent_session",
            enable_workspace_table_rls("agent_session"),
            disable_workspace_table_rls("agent_session"),
        ),
        (
            "agent_budget",
            enable_org_optional_workspace_table_rls("agent_budget"),
            disable_org_optional_workspace_table_rls("agent_budget"),
        ),
        (
            "agent_usage_counter",
            enable_org_optional_workspace_table_rls("agent_usage_counter"),
            disable_org_optional_workspace_table_rls("agent_usage_counter"),
        ),
        (
            "agent_usage_event",
            enable_org_optional_workspace_table_rls("agent_usage_event"),
            disable_org_optional_workspace_table_rls("agent_usage_event"),
        ),
        (
            "agent_model_access",
            enable_org_optional_workspace_table_rls("agent_model_access"),
            disable_org_optional_workspace_table_rls("agent_model_access"),
        ),
        (
            "agent_catalog",
            enable_agent_catalog_table_rls(),
            disable_agent_catalog_table_rls(),
        ),
    )

    async def _run_ddl(session: AsyncSession, sql: str) -> None:
        for stmt in sql.split(";"):
            if stmt.strip():
                await session.execute(sa.text(stmt))

    installed_disable_ddls: list[str] = []
    async with sessions() as session:
        await session.execute(
            sa.text(f'CREATE ROLE "{db_role}" NOLOGIN NOSUPERUSER NOBYPASSRLS')
        )
        await session.execute(
            sa.text(
                f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{db_role}"'
            )
        )
        existing_rls_tables = set(
            (
                await session.scalars(
                    sa.text(
                        "SELECT tablename FROM pg_policies WHERE schemaname = 'public'"
                    )
                )
            ).all()
        )
        for table_name, enable_ddl, disable_ddl in rls_tables:
            if table_name not in existing_rls_tables:
                await _run_ddl(session, enable_ddl)
                installed_disable_ddls.append(disable_ddl)
        await session.commit()

    try:
        async with sessions() as session:
            await session.execute(sa.text(f'SET LOCAL ROLE "{db_role}"'))
            await set_rls_context_from_role(session, org_admin)

            # Control: org admin has no workspace context, so direct reads see 0 rows.
            assert (
                await session.scalar(
                    sa.select(AgentPreset.id).where(AgentPreset.id == preset_id)
                )
                is None
            )
            assert (
                await session.scalar(
                    sa.select(AgentSession.id).where(AgentSession.id == root_session_id)
                )
                is None
            )

            budget_svc = AgentBudgetService(session=session, role=org_admin)
            preset_res = await budget_svc.upsert_budget(
                AgentBudgetUpsert(
                    scope_type=AgentBudgetScope.AGENT_PRESET,
                    scope_id=preset_id,
                    period=AgentBudgetPeriod.MONTHLY,
                    cap_usd=Decimal("5.00"),
                )
            )
            assert preset_res.budget.author_level is AgentBudgetAuthorLevel.ORG
            assert preset_res.budget.workspace_id == ws1_id
            assert [w.catalog_id for w in preset_res.unpriced_models] == [unpriced_id]
            assert (
                await session.scalar(
                    sa.text(f"SELECT current_setting('{RLS_VAR_BYPASS}', true)")
                )
                == RLS_BYPASS_OFF
            )

            session_res = await budget_svc.upsert_budget(
                AgentBudgetUpsert(
                    scope_type=AgentBudgetScope.SESSION,
                    scope_id=root_session_id,
                    period=AgentBudgetPeriod.CUMULATIVE,
                    cap_tokens=10_000,
                )
            )
            assert session_res.budget.author_level is AgentBudgetAuthorLevel.ORG
            assert session_res.budget.workspace_id == ws1_id
            assert (
                await session.scalar(
                    sa.text(f"SELECT current_setting('{RLS_VAR_BYPASS}', true)")
                )
                == RLS_BYPASS_OFF
            )

            with pytest.raises(TracecatValidationError, match="root sessions"):
                await budget_svc.upsert_budget(
                    AgentBudgetUpsert(
                        scope_type=AgentBudgetScope.SESSION,
                        scope_id=child_session_id,
                        period=AgentBudgetPeriod.CUMULATIVE,
                        cap_tokens=5_000,
                    )
                )
            assert (
                await session.scalar(
                    sa.text(f"SELECT current_setting('{RLS_VAR_BYPASS}', true)")
                )
                == RLS_BYPASS_OFF
            )

            usage_report = await AgentUsageReportingService(
                session=session, role=org_admin
            ).get_organization_usage(period=AgentBudgetPeriod.CUMULATIVE)
            assert [(p.scope_id, p.name) for p in usage_report.by_preset] == [
                (preset_id, "Triage Agent")
            ]
            assert (
                await session.scalar(
                    sa.text(f"SELECT current_setting('{RLS_VAR_BYPASS}', true)")
                )
                == RLS_BYPASS_OFF
            )
            await session.commit()

        # Cross-tenant isolation: another org's admin cannot target org1's preset or session.
        other_org_admin = Role(
            type="user",
            user_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
            workspace_id=None,
            service_id=org_admin.service_id,
            scopes=org_admin.scopes,
        )
        async with sessions() as session:
            await session.execute(sa.text(f'SET LOCAL ROLE "{db_role}"'))
            await set_rls_context_from_role(session, other_org_admin)
            other_svc = AgentBudgetService(session=session, role=other_org_admin)
            with pytest.raises(TracecatNotFoundError):
                await other_svc.upsert_budget(
                    AgentBudgetUpsert(
                        scope_type=AgentBudgetScope.AGENT_PRESET,
                        scope_id=preset_id,
                        period=AgentBudgetPeriod.MONTHLY,
                        cap_tokens=1_000,
                    )
                )
            with pytest.raises(TracecatNotFoundError):
                await other_svc.upsert_budget(
                    AgentBudgetUpsert(
                        scope_type=AgentBudgetScope.SESSION,
                        scope_id=root_session_id,
                        period=AgentBudgetPeriod.CUMULATIVE,
                        cap_tokens=1_000,
                    )
                )
            assert (
                await session.scalar(
                    sa.text(f"SELECT current_setting('{RLS_VAR_BYPASS}', true)")
                )
                == RLS_BYPASS_OFF
            )
    finally:
        async with sessions() as session:
            for ddl in reversed(installed_disable_ddls):
                await _run_ddl(session, ddl)
            await session.execute(
                sa.text(f'REVOKE ALL ON ALL TABLES IN SCHEMA public FROM "{db_role}"')
            )
            await session.execute(sa.text(f'DROP ROLE IF EXISTS "{db_role}"'))
            await session.commit()
