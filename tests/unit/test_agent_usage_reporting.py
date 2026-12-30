"""Organization, workspace, and session LLM usage reporting."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
import sqlalchemy as sa

from tests.unit.agent_usage_fixtures import SeededUsageTenant
from tracecat.agent.preset.types import AgentPresetVersionRef
from tracecat.agent.usage.enums import AgentUsageScope
from tracecat.agent.usage.reporting import AgentUsageReportingService
from tracecat.agent.usage.rollup import drain_usage_pending
from tracecat.agent.usage.service import record_llm_usage
from tracecat.agent.usage.types import LLMCallTarget, LLMUsage, LLMUsageAttribution
from tracecat.auth.types import Role
from tracecat.db.models import (
    AgentSession,
    AgentSessionUsage,
    AgentUsageCounter,
    AgentUsageEvent,
    AgentUsagePending,
)
from tracecat.exceptions import (
    ScopeDeniedError,
    TracecatValidationError,
)

pytestmark = pytest.mark.anyio
pytest_plugins = ["tests.unit.agent_usage_fixtures"]


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """No MinIO needed."""
    yield


async def test_usage_reporting_and_carry_over_across_all_scopes(
    usage_env: SeededUsageTenant,
) -> None:
    """Reporting aggregates org, workspace, credential, preset, model, and session rollups."""
    sessions = usage_env.sessions
    org_id = usage_env.org_id
    ws1_id = usage_env.ws1_id
    priced_id = usage_env.priced_catalog_id
    preset_id = usage_env.preset_id
    root_session_id = usage_env.root_session_id
    child_session_id = usage_env.child_session_id
    org_admin = usage_env.org_admin
    credential_id = uuid.uuid4()
    child_preset_id = uuid.uuid4()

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
    await drain_usage_pending()

    async with sessions() as session:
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

        # A child whose parent was deleted becomes a root but keeps its history.
        orphaning = await session.begin_nested()
        await session.execute(
            sa.update(AgentSession)
            .where(AgentSession.id == child_session_id)
            .values(spawned_by_session_id=None)
        )
        await session.flush()
        child_rows = sa.update(AgentUsageEvent).where(
            AgentUsageEvent.session_id == child_session_id
        )
        # Rows written before the migration or by old pods carry no root.
        for root in (root_session_id, None):
            await session.execute(child_rows.values(root_session_id=root))
            orphan_report = await reporting.get_session_usage(ws1_id, child_session_id)
            assert orphan_report.totals.cost_usd == Decimal("0.65")
            assert orphan_report.totals.call_count == 1
            assert orphan_report.own_totals.cost_usd == Decimal("0.65")
            assert orphan_report.subagent_totals.call_count == 0

        # A subagent call after orphaning lands on the orphan's own counter.
        grandchild = AgentSession(
            title="Grandchild",
            workspace_id=ws1_id,
            entity_type="workflow",
            entity_id=uuid.uuid4(),
            spawned_by_session_id=child_session_id,
        )
        session.add(grandchild)
        await session.flush()
        session.add_all(
            [
                AgentUsageEvent(
                    organization_id=org_id,
                    workspace_id=ws1_id,
                    session_id=grandchild.id,
                    root_session_id=child_session_id,
                    model_provider="anthropic",
                    model_name="claude-priced",
                    service_id="tracecat-agent-executor",
                    output_tokens=0,
                    cache_read_tokens=0,
                    cache_write_tokens=0,
                    input_tokens=10,
                    cost_usd=Decimal("0.10"),
                ),
                AgentSessionUsage(
                    session_id=grandchild.id,
                    workspace_id=ws1_id,
                    output_tokens=0,
                    cache_read_tokens=0,
                    cache_write_tokens=0,
                    input_tokens=10,
                    cost_usd=Decimal("0.10"),
                ),
                AgentUsageCounter(
                    organization_id=org_id,
                    workspace_id=ws1_id,
                    scope_type=AgentUsageScope.SESSION.value,
                    scope_id=child_session_id,
                    period_start=datetime.now(UTC).date().replace(day=1),
                    call_count=1,
                    input_tokens=10,
                    cost_usd=Decimal("0.10"),
                ),
            ]
        )
        await session.flush()
        orphan_report = await reporting.get_session_usage(ws1_id, child_session_id)
        assert orphan_report.totals.call_count == 2
        assert orphan_report.totals.cost_usd == Decimal("0.75")
        assert orphan_report.own_totals.cost_usd == Decimal("0.65")
        assert orphan_report.subagent_totals.call_count == 1
        assert orphan_report.subagent_totals.cost_usd == Decimal("0.10")
        await orphaning.rollback()

        # Deleting a spawned child cascade-deletes its AgentSessionUsage row, but
        # the root session's totals stay consistent with its counter and ledger.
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
    usage_env: SeededUsageTenant,
) -> None:
    """Legacy pre-counter usage stays intact after new calls land and includes child models."""
    sessions = usage_env.sessions
    org_id = usage_env.org_id
    ws1_id = usage_env.ws1_id
    priced_id = usage_env.priced_catalog_id
    root_session_id = usage_env.root_session_id
    child_session_id = usage_env.child_session_id
    org_admin = usage_env.org_admin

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
                    scope_type=AgentUsageScope.SESSION.value,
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
        await session.flush()
        # Pre-upgrade rows predate the queue trigger; the backfill counted them.
        await session.execute(
            sa.delete(AgentUsagePending).where(
                sa.tuple_(AgentUsagePending.seq, AgentUsagePending.created_at).in_(
                    sa.select(AgentUsageEvent.seq, AgentUsageEvent.created_at).where(
                        AgentUsageEvent.organization_id == org_id
                    )
                )
            )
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
    await drain_usage_pending()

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


async def test_subagent_inside_the_root_session_counts_as_subagent_usage(
    usage_env: SeededUsageTenant,
) -> None:
    """A subagent sharing the root's session is split out by its own preset; a fork's own call is not."""
    sessions = usage_env.sessions
    org_id = usage_env.org_id
    ws1_id = usage_env.ws1_id
    priced_id = usage_env.priced_catalog_id
    preset_id = usage_env.preset_id
    root_session_id = usage_env.root_session_id
    root_attribution = LLMUsageAttribution(
        session_id=root_session_id,
        workspace_id=ws1_id,
        organization_id=org_id,
        agent_preset_id=preset_id,
        root_session_id=root_session_id,
        root_preset_id=preset_id,
    )
    target = LLMCallTarget(
        model_provider="anthropic", model_name="claude-priced", catalog_id=priced_id
    )
    # Root's own call: $0.50.
    await record_llm_usage(
        root_attribution,
        service_id="tracecat-llm-gateway",
        target=target,
        usage=LLMUsage(input_tokens=100, output_tokens=200),
        call_id=uuid.uuid4(),
        created_at=datetime.now(UTC),
    )
    # A subagent in the same session, under its own preset: $0.30.
    await record_llm_usage(
        root_attribution,
        service_id="tracecat-llm-gateway",
        target=LLMCallTarget(
            model_provider="anthropic",
            model_name="claude-priced",
            catalog_id=priced_id,
            subagent_preset=AgentPresetVersionRef(
                preset_id=uuid.uuid4(), preset_version_id=uuid.uuid4()
            ),
        ),
        usage=LLMUsage(input_tokens=100, output_tokens=100),
        call_id=uuid.uuid4(),
        created_at=datetime.now(UTC),
    )
    # A fork names no preset but keeps the source's root preset: still its own call, $0.10.
    await record_llm_usage(
        LLMUsageAttribution(
            session_id=root_session_id,
            workspace_id=ws1_id,
            organization_id=org_id,
            root_session_id=root_session_id,
            root_preset_id=preset_id,
        ),
        service_id="tracecat-llm-gateway",
        target=target,
        usage=LLMUsage(input_tokens=100),
        call_id=uuid.uuid4(),
        created_at=datetime.now(UTC),
    )
    await drain_usage_pending()

    async with sessions() as session:
        reporting = AgentUsageReportingService(
            session=session, role=usage_env.org_admin
        )
        report = await reporting.get_session_usage(ws1_id, root_session_id)
        assert report.totals.cost_usd == Decimal("0.90")
        assert report.totals.call_count == 3
        assert report.own_totals.cost_usd == Decimal("0.60")
        assert report.own_totals.total_tokens == 400
        assert report.own_totals.call_count == 2
        assert report.subagent_totals.cost_usd == Decimal("0.30")
        assert report.subagent_totals.total_tokens == 200
        assert report.subagent_totals.call_count == 1


async def test_org_usage_requires_org_settings_read_not_baseline_org_read(
    usage_env: SeededUsageTenant,
) -> None:
    """A baseline member with only org:read cannot read organization-wide usage."""
    sessions = usage_env.sessions
    org_id = usage_env.org_id
    ws1_id = usage_env.ws1_id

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


async def test_month_whose_next_month_overflows_is_a_validation_error(
    usage_env: SeededUsageTenant,
) -> None:
    """December 9999 has no next month to bound the ledger range, so it is rejected."""
    async with usage_env.sessions() as session:
        reporting = AgentUsageReportingService(
            session=session, role=usage_env.org_admin
        )
        with pytest.raises(TracecatValidationError, match="out of range"):
            await reporting.get_organization_usage(month=date(9999, 12, 15))
        with pytest.raises(TracecatValidationError, match="out of range"):
            await reporting.get_workspace_usage(
                usage_env.ws1_id, month=date(9999, 12, 1)
            )
