"""Organization, workspace, and session LLM usage reporting and outbox rollup scope parity."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
import sqlalchemy as sa

from tests.unit.agent_budget_fixtures import SeededBudgetTenant
from tracecat.agent.common.exceptions import (
    AgentBudgetExceededError,
    AgentModelUnpricedError,
)
from tracecat.agent.preset.types import AgentPresetVersionRef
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
)
from tracecat.auth.types import Role
from tracecat.db.models import (
    AgentBudget,
    AgentSession,
    AgentSessionUsage,
    AgentUsageCounter,
    AgentUsageEvent,
)
from tracecat.exceptions import (
    ScopeDeniedError,
)

pytestmark = pytest.mark.anyio
pytest_plugins = ["tests.unit.agent_budget_fixtures"]


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """No MinIO needed."""
    yield


async def test_usage_reporting_and_carry_over_across_all_scopes(
    budget_env: SeededBudgetTenant,
) -> None:
    """Reporting aggregates org, workspace, credential, preset, model, and session rollups."""
    sessions = budget_env.sessions
    org_id = budget_env.org_id
    ws1_id = budget_env.ws1_id
    priced_id = budget_env.priced_catalog_id
    unpriced_id = budget_env.unpriced_catalog_id
    preset_id = budget_env.preset_id
    root_session_id = budget_env.root_session_id
    child_session_id = budget_env.child_session_id
    org_admin = budget_env.org_admin
    credential_id = uuid.uuid4()
    child_preset_id = uuid.uuid4()

    # Configure preset budget ($1.00 monthly) via service and seed a credential
    # budget ($2.00 monthly) directly (named provider keys are not yet provisioned).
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
        session.add(
            AgentBudget(
                organization_id=org_id,
                workspace_id=None,
                scope_type=AgentBudgetScope.CREDENTIAL.value,
                scope_id=credential_id,
                period=AgentBudgetPeriod.MONTHLY.value,
                author_level=AgentBudgetAuthorLevel.ORG.value,
                cap_usd=Decimal("2.00"),
                enabled=True,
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
        ),
        service_id="tracecat-llm-gateway",
        target=LLMCallTarget(
            model_provider="anthropic",
            model_name="claude-priced",
            catalog_id=priced_id,
            credential_id=credential_id,
        ),
        usage=LLMUsage(input_tokens=100, output_tokens=200),
        call_id=uuid.uuid4(),
        created_at=datetime.now(UTC),
    )
    await record_llm_usage(
        LLMUsageAttribution(
            session_id=child_session_id,
            workspace_id=ws1_id,
            organization_id=org_id,
            agent_preset_id=preset_id,
            root_session_id=root_session_id,
            root_preset_id=preset_id,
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
        call_id=uuid.uuid4(),
        created_at=datetime.now(UTC),
    )
    await drain_usage_outbox()

    # Carry-over: resolving budgets for the continuation sees $1.15 already spent (past $1.00 + 10% grace = $1.10).
    scopes = BudgetScopes.resolve(
        organization_id=org_id,
        workspace_id=ws1_id,
        session_id=root_session_id,
        root_session_id=root_session_id,
        root_preset_id=preset_id,
        credential_id=credential_id,
    )
    async with sessions() as session:
        budget_svc = AgentBudgetService(session=session, role=org_admin)
        resolved = await budget_svc.resolve_effective_budgets(scopes)
        assert sorted((c.unit, c.cap, c.spent) for c in resolved) == [
            ("usd", Decimal("1.00"), Decimal("1.15")),
            ("usd", Decimal("2.00"), Decimal("1.15")),
        ]

        # Hard check refuses priced call because $1.15 >= $1.10 (cap + 10% grace).
        with pytest.raises(AgentBudgetExceededError):
            await budget_svc.check_hard_budget_before_call(
                scopes,
                catalog_id=priced_id,
            )

        # Unpriced model under active USD budget fails closed before upstream call.
        with pytest.raises(AgentModelUnpricedError):
            await budget_svc.check_hard_budget_before_call(
                scopes,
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

        # Calling get_session_usage on a spawned child aggregates its subtree from
        # AgentSessionUsage instead of returning zero against the root-only counter.
        child_report = await reporting.get_session_usage(ws1_id, child_session_id)
        assert child_report.totals.cost_usd == Decimal("0.65")
        assert child_report.own_totals.cost_usd == Decimal("0.65")
        assert child_report.subagent_totals.cost_usd == Decimal("0")
        assert child_report.totals.call_count == 1
        assert child_report.own_totals.call_count == 1
        assert child_report.subagent_totals.call_count == 0
        assert len(child_report.by_model) == 1

        # Deleting a spawned child cascade-deletes its AgentSessionUsage row, but
        # the root session's totals stay consistent with its counter, budget, and ledger.
        child_session = await session.scalar(
            sa.select(AgentSession).where(AgentSession.id == child_session_id)
        )
        assert child_session is not None
        await session.delete(child_session)
        await session.flush()

        after_delete = await reporting.get_session_usage(ws1_id, root_session_id)
        assert after_delete.totals.cost_usd == Decimal("1.15")
        assert after_delete.totals.total_tokens == 750
        assert after_delete.totals.call_count == 2
        assert after_delete.own_totals.cost_usd == Decimal("0.50")
        assert after_delete.subagent_totals.cost_usd == Decimal("0.65")
        assert after_delete.subagent_totals.total_tokens == 450
        assert after_delete.subagent_totals.call_count == 1
        assert after_delete.by_model[0].totals.call_count == 2

        # Pruning the root's ledger row (simulating partition drop) must not shift
        # pruned root calls into subagent_totals.call_count.
        await session.execute(
            sa.delete(AgentUsageEvent).where(
                AgentUsageEvent.session_id == root_session_id
            )
        )
        await session.flush()

        after_prune = await reporting.get_session_usage(ws1_id, root_session_id)
        assert after_prune.totals.call_count == 2
        assert after_prune.own_totals.call_count == 0
        assert after_prune.subagent_totals.call_count == 1
        assert after_prune.totals.cost_usd == Decimal("1.15")
        assert after_prune.own_totals.cost_usd == Decimal("0.50")
        assert after_prune.subagent_totals.cost_usd == Decimal("0.65")


async def test_legacy_session_usage_preserved_after_post_upgrade_call_and_descendant_models(
    budget_env: SeededBudgetTenant,
) -> None:
    """Legacy pre-counter usage stays intact after new calls land and includes child models."""
    sessions = budget_env.sessions
    org_id = budget_env.org_id
    ws1_id = budget_env.ws1_id
    priced_id = budget_env.priced_catalog_id
    root_session_id = budget_env.root_session_id
    child_session_id = budget_env.child_session_id
    org_admin = budget_env.org_admin

    # Seed legacy pre-upgrade ledger rows, session totals, and the backfilled
    # root-session counter row (representing the migration backfill before cutover).
    async with sessions() as session:
        session.add_all(
            [
                AgentSessionUsage(
                    session_id=root_session_id,
                    workspace_id=ws1_id,
                    input_tokens=1000,
                    output_tokens=200,
                    cache_read_tokens=0,
                    cache_write_tokens=0,
                    cost_usd=Decimal("1.00"),
                ),
                AgentSessionUsage(
                    session_id=child_session_id,
                    workspace_id=ws1_id,
                    input_tokens=500,
                    output_tokens=100,
                    cache_read_tokens=0,
                    cache_write_tokens=0,
                    cost_usd=Decimal("0.50"),
                ),
                AgentUsageCounter(
                    organization_id=org_id,
                    scope_type=AgentBudgetScope.SESSION.value,
                    scope_id=root_session_id,
                    period_start=datetime.now(UTC).date().replace(day=1),
                    workspace_id=ws1_id,
                    input_tokens=1500,
                    output_tokens=300,
                    cache_read_tokens=0,
                    cache_write_tokens=0,
                    cost_usd=Decimal("1.50"),
                    call_count=2,
                    unpriced_call_count=0,
                ),
                AgentUsageEvent(
                    organization_id=org_id,
                    workspace_id=ws1_id,
                    session_id=root_session_id,
                    root_session_id=None,
                    model_provider="anthropic",
                    model_name="legacy-root-model",
                    service_id="tracecat-api",
                    input_tokens=1000,
                    output_tokens=200,
                    cache_read_tokens=0,
                    cache_write_tokens=0,
                    cost_usd=Decimal("1.00"),
                ),
                AgentUsageEvent(
                    organization_id=org_id,
                    workspace_id=ws1_id,
                    session_id=child_session_id,
                    root_session_id=None,
                    model_provider="openai",
                    model_name="legacy-child-model",
                    service_id="tracecat-api",
                    input_tokens=500,
                    output_tokens=100,
                    cache_read_tokens=0,
                    cache_write_tokens=0,
                    cost_usd=Decimal("0.50"),
                ),
            ]
        )
        await session.commit()

    # Now record one post-upgrade call (which increments the counter by $0.10).
    await record_llm_usage(
        attribution=LLMUsageAttribution(
            session_id=root_session_id,
            workspace_id=ws1_id,
            organization_id=org_id,
            root_session_id=root_session_id,
        ),
        target=LLMCallTarget(
            model_name="claude-priced",
            model_provider="anthropic",
            catalog_id=priced_id,
        ),
        usage=LLMUsage(input_tokens=100, output_tokens=0),
        service_id="tracecat-api",
        call_id=uuid.uuid4(),
        created_at=datetime.now(UTC),
    )
    await drain_usage_outbox()

    async with sessions() as session:
        reporting = AgentUsageReportingService(session=session, role=org_admin)
        report = await reporting.get_session_usage(ws1_id, root_session_id)
        # Historical + post-upgrade totals are preserved (never drops to $0.10).
        assert report.own_totals.cost_usd == Decimal("1.10")
        assert report.totals.cost_usd == Decimal("1.60")
        assert report.subagent_totals.cost_usd == Decimal("0.50")
        assert report.own_totals.call_count == 2
        assert report.subagent_totals.call_count == 1
        assert report.totals.call_count == 3
        model_names = {m.model_name for m in report.by_model}
        assert {
            "legacy-root-model",
            "legacy-child-model",
            "claude-priced",
        } <= model_names


async def test_org_usage_requires_org_settings_read_not_baseline_org_read(
    budget_env: SeededBudgetTenant,
) -> None:
    """A baseline member with only org:read cannot read organization-wide usage."""
    sessions = budget_env.sessions
    org_id = budget_env.org_id
    ws1_id = budget_env.ws1_id

    baseline_member = Role(
        type="user",
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
        organization_id=org_id,
        workspace_id=ws1_id,
        scopes=frozenset({"org:read", "agent:read"}),
    )
    async with sessions() as session:
        reporting = AgentUsageReportingService(session=session, role=baseline_member)
        with pytest.raises(ScopeDeniedError) as exc_info:
            await reporting.get_organization_usage()
        assert "org:settings:read" in exc_info.value.required_scopes

        # Route decorator also gates GET /organization/agent-usage on org:settings:read.
        from tracecat.agent.usage import router as usage_router
        from tracecat.contexts import ctx_role

        token = ctx_role.set(baseline_member)
        try:
            with pytest.raises(ScopeDeniedError) as route_exc:
                await usage_router.get_organization_agent_usage(
                    role=baseline_member,
                    session=session,
                )
            assert "org:settings:read" in route_exc.value.required_scopes
        finally:
            ctx_role.reset(token)


@pytest.mark.parametrize(
    (
        "target_session",
        "explicit_root",
        "use_subagent_preset",
        "with_credential",
        "event_ts",
        "expected_month",
    ),
    [
        pytest.param(
            "root",
            True,
            False,
            True,
            datetime(2026, 11, 30, 23, 59, 59, tzinfo=UTC),
            date(2026, 11, 1),
            id="new-pod-with-credential-nov",
        ),
        pytest.param(
            "root",
            True,
            True,
            True,
            datetime(2026, 12, 1, 0, 0, 1, tzinfo=UTC),
            date(2026, 12, 1),
            id="new-pod-inline-subagent-dec",
        ),
        pytest.param(
            "root",
            False,
            True,
            False,
            datetime(2026, 12, 1, 0, 0, 1, tzinfo=UTC),
            date(2026, 12, 1),
            id="old-pod-inline-subagent-dec",
        ),
        pytest.param(
            "child",
            False,
            True,
            False,
            datetime(2026, 12, 1, 0, 0, 1, tzinfo=UTC),
            date(2026, 12, 1),
            id="old-pod-spawned-child-dec",
        ),
    ],
)
async def test_outbox_rollup_scope_matrix(
    budget_env: SeededBudgetTenant,
    target_session: str,
    explicit_root: bool,
    use_subagent_preset: bool,
    with_credential: bool,
    event_ts: datetime,
    expected_month: date,
) -> None:
    """Outbox + rollup attributes new-pod, old-pod, inline-subagent, credential, and month-boundary calls to root scopes."""
    sessions = budget_env.sessions
    org_id = budget_env.org_id
    ws1_id = budget_env.ws1_id
    priced_id = budget_env.priced_catalog_id
    preset_id = budget_env.preset_id
    root_session_id = budget_env.root_session_id
    child_session_id = budget_env.child_session_id

    subagent_preset_id = uuid.uuid4()
    credential_id = uuid.uuid4() if with_credential else None
    session_id = root_session_id if target_session == "root" else child_session_id

    async with sessions() as session:
        await session.execute(
            sa.update(AgentSession)
            .where(AgentSession.id == root_session_id)
            .values(agent_preset_id=preset_id)
        )
        await session.commit()

    await record_llm_usage(
        LLMUsageAttribution(
            session_id=session_id,
            workspace_id=ws1_id,
            organization_id=org_id,
            agent_preset_id=subagent_preset_id if use_subagent_preset else preset_id,
            root_session_id=root_session_id if explicit_root else None,
            root_preset_id=preset_id if explicit_root else None,
        ),
        service_id="tracecat-llm-gateway",
        target=LLMCallTarget(
            model_provider="anthropic",
            model_name="claude-priced",
            catalog_id=priced_id,
            credential_id=credential_id,
        ),
        usage=LLMUsage(input_tokens=100, output_tokens=50),
        call_id=uuid.uuid4(),
        created_at=event_ts,
    )
    await drain_usage_outbox()

    async with sessions() as session:
        ledger_row = await session.scalar(
            sa.select(AgentUsageEvent).where(AgentUsageEvent.organization_id == org_id)
        )
        assert ledger_row is not None
        assert ledger_row.root_session_id == root_session_id
        assert ledger_row.root_preset_id == preset_id

        rows = (
            await session.scalars(
                sa.select(AgentUsageCounter).where(
                    AgentUsageCounter.organization_id == org_id
                )
            )
        ).all()
        assert not any(r.scope_id == subagent_preset_id for r in rows)
        assert not any(
            r.scope_type == AgentBudgetScope.SESSION.value
            and r.scope_id == child_session_id
            for r in rows
        )
        by_scope = {(r.scope_type, r.scope_id): r for r in rows}
        expected_scopes: list[tuple[str, uuid.UUID, uuid.UUID | None]] = [
            (AgentBudgetScope.ORGANIZATION.value, org_id, None),
            (AgentBudgetScope.WORKSPACE.value, ws1_id, ws1_id),
            (AgentBudgetScope.SESSION.value, root_session_id, ws1_id),
            (AgentBudgetScope.AGENT_PRESET.value, preset_id, ws1_id),
        ]
        if credential_id is not None:
            expected_scopes.append(
                (AgentBudgetScope.CREDENTIAL.value, credential_id, None)
            )
        assert set(by_scope) == {(st, sid) for st, sid, _ in expected_scopes}
        for scope_type, scope_id, expected_ws in expected_scopes:
            row = by_scope[(scope_type, scope_id)]
            assert row.cost_usd == Decimal("0.20")
            assert row.input_tokens + row.output_tokens == 150
            assert row.call_count == 1
            assert row.workspace_id == expected_ws
            assert row.period_start == expected_month


async def test_concurrent_ledger_inserts_do_not_deadlock(
    budget_env: SeededBudgetTenant,
) -> None:
    """Concurrent writes append to outbox without counter lock contention and roll up exactly once."""
    sessions = budget_env.sessions
    org_id = budget_env.org_id
    ws1_id = budget_env.ws1_id
    priced_id = budget_env.priced_catalog_id
    preset_id = budget_env.preset_id
    root_session_id = budget_env.root_session_id
    child_session_id = budget_env.child_session_id

    credential_id = uuid.uuid4()
    workers = 16

    async def _write(i: int) -> None:
        await record_llm_usage(
            LLMUsageAttribution(
                session_id=root_session_id if i % 2 == 0 else child_session_id,
                workspace_id=ws1_id,
                organization_id=org_id,
                agent_preset_id=preset_id,
                root_session_id=root_session_id,
                root_preset_id=preset_id,
            ),
            service_id="tracecat-llm-gateway",
            target=LLMCallTarget(
                model_provider="anthropic",
                model_name="claude-priced",
                catalog_id=priced_id,
                credential_id=credential_id,
            ),
            usage=LLMUsage(input_tokens=10, output_tokens=5),
            call_id=uuid.uuid4(),
            created_at=datetime.now(UTC),
        )

    await asyncio.gather(*(_write(i) for i in range(workers)))
    await drain_usage_outbox()

    async with sessions() as session:
        rows = (
            await session.scalars(
                sa.select(AgentUsageCounter).where(
                    AgentUsageCounter.organization_id == org_id
                )
            )
        ).all()
        assert len(rows) == 5
        for row in rows:
            assert row.call_count == workers
            assert row.input_tokens == workers * 10
            assert row.output_tokens == workers * 5
            assert row.cost_usd == Decimal("0.02") * workers
