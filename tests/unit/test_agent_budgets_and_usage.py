"""Budget CRUD, unpriced-model warnings, carry-over resolution, and usage reporting."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from decimal import Decimal

import pytest
import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG
from tracecat.agent.access.schemas import WorkspaceAgentModelAccessUpdate
from tracecat.agent.access.service import AgentModelAccessService
from tracecat.agent.common.exceptions import (
    AgentBudgetExceededError,
    AgentModelUnpricedError,
)
from tracecat.agent.preset.types import AgentPresetVersionRef
from tracecat.agent.usage.budget_service import (
    AgentBudgetService,
    check_hard_budget_before_call,
    resolve_effective_budgets,
)
from tracecat.agent.usage.enums import AgentBudgetPeriod, AgentBudgetScope
from tracecat.agent.usage.reporting import AgentUsageReportingService
from tracecat.agent.usage.schemas import AgentBudgetUpsert
from tracecat.agent.usage.service import record_llm_usage
from tracecat.agent.usage.types import LLMCallTarget, LLMUsage, LLMUsageAttribution
from tracecat.auth.types import Role
from tracecat.db.models import (
    AgentCatalog,
    AgentPreset,
    AgentSession,
    Organization,
    Workspace,
)
from tracecat.exceptions import TracecatAuthorizationError

pytestmark = pytest.mark.anyio


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """No MinIO needed."""
    yield


@pytest.fixture
async def budget_env(
    db: None, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[dict[str, object]]:
    """Isolated org, two workspaces, preset, sessions, priced and unpriced catalog rows."""
    del db
    org_id = uuid.uuid4()
    ws1_id = uuid.uuid4()
    ws2_id = uuid.uuid4()
    engine = create_async_engine(TEST_DB_CONFIG.test_url, poolclass=NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(
        "tracecat.service.get_async_session_context_manager", lambda: sessions()
    )
    try:
        async with sessions() as session:
            session.add(
                Organization(
                    id=org_id,
                    name="Budget test org",
                    slug=f"budget-test-{org_id.hex[:8]}",
                )
            )
            await session.flush()
            session.add_all(
                [
                    Workspace(id=ws1_id, name="Alpha WS", organization_id=org_id),
                    Workspace(id=ws2_id, name="Beta WS", organization_id=org_id),
                ]
            )
            await session.flush()
            priced_catalog = AgentCatalog(
                organization_id=org_id,
                model_provider="anthropic",
                model_name="claude-priced",
                model_metadata={
                    "input_cost_per_token": 0.001,
                    "output_cost_per_token": 0.002,
                },
            )
            unpriced_catalog = AgentCatalog(
                organization_id=org_id,
                model_provider="custom",
                model_name="local-unpriced",
                model_metadata={},
            )
            preset = AgentPreset(
                workspace_id=ws1_id,
                name="Triage Agent",
                slug="triage-agent",
                model_provider="anthropic",
                model_name="claude-priced",
            )
            root_session = AgentSession(
                title="Root session",
                workspace_id=ws1_id,
                entity_type="workflow",
                entity_id=uuid.uuid4(),
            )
            session.add_all([priced_catalog, unpriced_catalog, preset, root_session])
            await session.flush()
            preset.catalog_id = priced_catalog.id
            child_session = AgentSession(
                title="Child subagent session",
                workspace_id=ws1_id,
                entity_type="workflow",
                entity_id=uuid.uuid4(),
                spawned_by_session_id=root_session.id,
            )
            session.add(child_session)
            await session.commit()

            env: dict[str, object] = {
                "sessions": sessions,
                "org_id": org_id,
                "ws1_id": ws1_id,
                "ws2_id": ws2_id,
                "priced_catalog_id": priced_catalog.id,
                "unpriced_catalog_id": unpriced_catalog.id,
                "preset_id": preset.id,
                "root_session_id": root_session.id,
                "child_session_id": child_session.id,
                "org_admin": Role(
                    type="user",
                    user_id=uuid.uuid4(),
                    service_id="tracecat-api",
                    organization_id=org_id,
                    workspace_id=ws1_id,
                    scopes=frozenset(
                        {
                            "org:read",
                            "org:settings:read",
                            "org:settings:update",
                            "org:settings:delete",
                            "agent:read",
                            "agent:create",
                            "agent:update",
                            "agent:delete",
                        }
                    ),
                ),
                "ws_editor": Role(
                    type="user",
                    user_id=uuid.uuid4(),
                    service_id="tracecat-api",
                    organization_id=org_id,
                    workspace_id=ws1_id,
                    scopes=frozenset({"agent:read", "agent:update", "agent:delete"}),
                ),
            }
        yield env
    finally:
        async with sessions() as session:
            await session.execute(
                sa.delete(Workspace).where(Workspace.id.in_([ws1_id, ws2_id]))
            )
            await session.execute(
                sa.delete(Organization).where(Organization.id == org_id)
            )
            await session.commit()
        await engine.dispose()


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


async def test_budget_crud_and_unpriced_model_warnings(
    budget_env: dict[str, object],
) -> None:
    """Creating a USD budget or enabling an unpriced model under one emits warnings."""
    sessions = budget_env["sessions"]
    assert isinstance(sessions, async_sessionmaker)
    org_id = budget_env["org_id"]
    ws1_id = budget_env["ws1_id"]
    ws2_id = budget_env["ws2_id"]
    priced_id = budget_env["priced_catalog_id"]
    unpriced_id = budget_env["unpriced_catalog_id"]
    org_admin = budget_env["org_admin"]
    ws_editor = budget_env["ws_editor"]
    assert isinstance(org_id, uuid.UUID)
    assert isinstance(ws1_id, uuid.UUID)
    assert isinstance(ws2_id, uuid.UUID)
    assert isinstance(priced_id, uuid.UUID)
    assert isinstance(unpriced_id, uuid.UUID)
    assert isinstance(org_admin, Role)
    assert isinstance(ws_editor, Role)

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

    # Workspace editor cannot modify an org budget or another workspace's budget.
    async with sessions() as session:
        svc = AgentBudgetService(session=session, role=ws_editor)
        with pytest.raises(TracecatAuthorizationError):
            await svc.upsert_budget(
                AgentBudgetUpsert(
                    scope_type=AgentBudgetScope.WORKSPACE,
                    scope_id=ws2_id,
                    cap_tokens=500,
                ),
                workspace_id=ws1_id,
            )

    # Token-only budget on workspace emits zero unpriced-model warnings.
    async with sessions() as session:
        svc = AgentBudgetService(session=session, role=ws_editor)
        ws_res = await svc.upsert_budget(
            AgentBudgetUpsert(
                scope_type=AgentBudgetScope.WORKSPACE,
                scope_id=ws1_id,
                period=AgentBudgetPeriod.CUMULATIVE,
                cap_tokens=10_000,
            ),
            workspace_id=ws1_id,
        )
        await session.commit()
        assert ws_res.unpriced_models == []


async def test_usage_reporting_and_carry_over_across_all_scopes(
    budget_env: dict[str, object],
) -> None:
    """Reporting aggregates org, workspace, credential, preset, model, and session rollups."""
    sessions = budget_env["sessions"]
    assert isinstance(sessions, async_sessionmaker)
    org_id = budget_env["org_id"]
    ws1_id = budget_env["ws1_id"]
    priced_id = budget_env["priced_catalog_id"]
    unpriced_id = budget_env["unpriced_catalog_id"]
    preset_id = budget_env["preset_id"]
    root_session_id = budget_env["root_session_id"]
    child_session_id = budget_env["child_session_id"]
    org_admin = budget_env["org_admin"]
    assert isinstance(org_id, uuid.UUID)
    assert isinstance(ws1_id, uuid.UUID)
    assert isinstance(priced_id, uuid.UUID)
    assert isinstance(unpriced_id, uuid.UUID)
    assert isinstance(preset_id, uuid.UUID)
    assert isinstance(root_session_id, uuid.UUID)
    assert isinstance(child_session_id, uuid.UUID)
    assert isinstance(org_admin, Role)
    credential_id = uuid.uuid4()
    child_preset_id = uuid.uuid4()

    # Configure preset budget ($1.00 monthly) and credential budget ($2.00 monthly).
    async with sessions() as session:
        budget_svc = AgentBudgetService(session=session, role=org_admin)
        await budget_svc.upsert_budget(
            AgentBudgetUpsert(
                scope_type=AgentBudgetScope.AGENT_PRESET,
                scope_id=preset_id,
                period=AgentBudgetPeriod.MONTHLY,
                cap_usd=Decimal("1.00"),
            )
        )
        await budget_svc.upsert_budget(
            AgentBudgetUpsert(
                scope_type=AgentBudgetScope.CREDENTIAL,
                scope_id=credential_id,
                period=AgentBudgetPeriod.MONTHLY,
                cap_usd=Decimal("2.00"),
            )
        )
        await session.commit()

    # Record a root call ($0.50: 100 in * 0.001 + 200 out * 0.002) and a child subagent call ($0.65).
    await record_llm_usage(
        LLMUsageAttribution(
            session_id=root_session_id,
            workspace_id=ws1_id,
            organization_id=org_id,
            agent_preset_id=preset_id,
            root_session_id=root_session_id,
            root_preset_id=preset_id,
            credential_id=credential_id,
        ),
        service_id="tracecat-llm-gateway",
        target=LLMCallTarget(
            model_provider="anthropic",
            model_name="claude-priced",
            catalog_id=priced_id,
            credential_id=credential_id,
        ),
        usage=LLMUsage(input_tokens=100, output_tokens=200),
    )
    await record_llm_usage(
        LLMUsageAttribution(
            session_id=child_session_id,
            workspace_id=ws1_id,
            organization_id=org_id,
            agent_preset_id=preset_id,
            root_session_id=root_session_id,
            root_preset_id=preset_id,
            credential_id=credential_id,
        ),
        service_id="tracecat-agent-executor",
        target=LLMCallTarget(
            model_provider="anthropic",
            model_name="claude-priced",
            catalog_id=priced_id,
            subagent_preset=AgentPresetVersionRef(
                preset_id=child_preset_id, preset_version_id=uuid.uuid4()
            ),
            credential_id=credential_id,
        ),
        usage=LLMUsage(input_tokens=250, output_tokens=200),
    )

    # Carry-over: resolving budgets for the continuation sees $1.15 already spent (past $1.00 + 10% grace = $1.10).
    async with sessions() as session:
        resolved = await resolve_effective_budgets(
            session,
            organization_id=org_id,
            workspace_id=ws1_id,
            root_session_id=root_session_id,
            root_preset_id=preset_id,
            credential_id=credential_id,
        )
        by_type = {s.scope_type: s for s in resolved}
        assert by_type[AgentBudgetScope.AGENT_PRESET].spent_usd == Decimal("1.15")
        assert by_type[AgentBudgetScope.CREDENTIAL].spent_usd == Decimal("1.15")

        # Hard check refuses priced call because $1.15 >= $1.10 (cap + 10% grace).
        with pytest.raises(AgentBudgetExceededError):
            await check_hard_budget_before_call(
                session,
                organization_id=org_id,
                workspace_id=ws1_id,
                root_session_id=root_session_id,
                root_preset_id=preset_id,
                credential_id=credential_id,
                catalog_id=priced_id,
            )

        # Unpriced model under active USD budget fails closed before upstream call.
        with pytest.raises(AgentModelUnpricedError):
            await check_hard_budget_before_call(
                session,
                organization_id=org_id,
                workspace_id=ws1_id,
                root_session_id=root_session_id,
                root_preset_id=preset_id,
                credential_id=credential_id,
                catalog_id=unpriced_id,
            )

        # Reporting endpoints return matching totals and breakdowns.
        reporting = AgentUsageReportingService(session=session, role=org_admin)
        org_report = await reporting.get_organization_usage()
        assert org_report.totals.cost_usd == Decimal("1.15")
        assert org_report.totals.total_tokens == 750
        assert org_report.totals.call_count == 2
        assert len(org_report.by_workspace) == 1
        assert org_report.by_workspace[0].name == "Alpha WS"
        assert len(org_report.by_credential) == 1
        assert org_report.by_credential[0].scope_id == credential_id
        assert len(org_report.by_preset) == 1
        assert org_report.by_preset[0].name == "Triage Agent"
        assert len(org_report.by_model) == 1
        assert org_report.by_model[0].model_name == "claude-priced"

        ws_report = await reporting.get_workspace_usage(ws1_id)
        assert ws_report.totals.cost_usd == Decimal("1.15")
        assert len(ws_report.by_credential) == 1
        assert len(ws_report.by_preset) == 1
        assert len(ws_report.by_model) == 1

        session_report = await reporting.get_session_usage(ws1_id, root_session_id)
        assert session_report.totals.cost_usd == Decimal("1.15")
        assert session_report.own_totals.cost_usd == Decimal("0.50")
        assert session_report.subagent_totals.cost_usd == Decimal("0.65")
        assert session_report.totals.call_count == 2
        assert session_report.own_totals.call_count == 1
        assert session_report.subagent_totals.call_count == 1
