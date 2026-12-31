"""Hard LLM budgets: one reservation per call, settled by the usage rollup, on real Postgres.

Invariants:
- A call is admitted only if every covering budget has room, else nothing is held.
- A call is always in its reservation or in the counters, never both, never neither.
- Holds of crashed callers lapse; running calls keep extending theirs.
- Orgs with no enabled budget write nothing.
"""

from __future__ import annotations

import asyncio
import tempfile
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock

import httpx
import orjson
import pytest
import sqlalchemy as sa
from aiocache import Cache
from litellm.litellm_core_utils.litellm_logging import Logging
from litellm.proxy._types import ProxyException, UserAPIKeyAuth
from litellm.types.utils import CallTypesLiteral
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError

from tests.unit.agent_usage_fixtures import SeededUsageTenant, seed_usage_tenant
from tracecat.agent import gateway as gateway_mod
from tracecat.agent import gateway_budget as gateway_budget_mod
from tracecat.agent import llm as llm_mod
from tracecat.agent.catalog.model_lookup import query_selected_model_facts
from tracecat.agent.catalog.types import CatalogModelFacts, ModelSelection
from tracecat.agent.common.exceptions import (
    AgentBudgetExceededError,
    AgentBudgetUnavailableError,
)
from tracecat.agent.sandbox.llm_proxy import (
    LLMProxyError,
    LLMRoute,
    LLMRoutingPlan,
    LLMSocketProxy,
)
from tracecat.agent.sandbox.llm_usage_meter import LLMUsageRecorder
from tracecat.agent.usage import budget as budget_mod
from tracecat.agent.usage import rollup as rollup_mod
from tracecat.agent.usage.budget import (
    BudgetHold,
    hold_llm_call,
    release_llm_call,
    reserve_llm_call,
)
from tracecat.agent.usage.enums import AgentUsagePeriod, AgentUsageScope
from tracecat.agent.usage.rollup import drain_usage_pending
from tracecat.agent.usage.service import record_llm_usage
from tracecat.agent.usage.types import (
    BudgetCall,
    BudgetEstimate,
    LLMCallTarget,
    LLMUsage,
    LLMUsageAttribution,
)
from tracecat.db.models import (
    AgentBudget,
    AgentBudgetBalance,
    AgentBudgetReservation,
    AgentUsageCounter,
)
from tracecat.identifiers import WorkspaceID
from tracecat.runtime.errors import RuntimeErrorKind

pytestmark = pytest.mark.anyio

# 100 input + 100 output tokens at the fixture's rates cost $0.30.
SPEND = LLMUsage(input_tokens=100, output_tokens=100)
SPEND_USD = Decimal("0.30")


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """No MinIO needed."""
    yield


@pytest.fixture
def llm_budget_holds_skipped() -> None:
    """Run the real budget holds."""


@pytest.fixture
async def tenant(
    db: None, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[SeededUsageTenant]:
    del db
    async with seed_usage_tenant(monkeypatch, preset_on_root=True) as seeded:
        engine = seeded.sessions.kw["bind"]
        monkeypatch.setattr(budget_mod, "get_async_engine", lambda: engine)

        async def load_facts(
            organization_id: uuid.UUID, selections: list[ModelSelection]
        ) -> list[CatalogModelFacts]:
            async with seeded.sessions() as session:
                return await query_selected_model_facts(
                    session, org_id=organization_id, selections=selections
                )

        monkeypatch.setattr(budget_mod, "load_selected_model_facts", load_facts)
        monkeypatch.setattr(budget_mod, "_confirmed_empty", Cache(Cache.MEMORY, ttl=60))
        yield seeded


def _attribution(tenant: SeededUsageTenant) -> LLMUsageAttribution:
    return LLMUsageAttribution(
        session_id=tenant.root_session_id,
        workspace_id=tenant.ws1_id,
        organization_id=tenant.org_id,
        agent_preset_id=tenant.preset_id,
        root_session_id=tenant.root_session_id,
        root_preset_id=tenant.preset_id,
    )


def _call(
    tenant: SeededUsageTenant,
    *,
    created_at: datetime | None = None,
    credential_id: uuid.UUID | None = None,
) -> BudgetCall:
    return BudgetCall.for_attribution(
        _attribution(tenant),
        credential_id=credential_id,
        call_id=uuid.uuid4(),
        created_at=created_at or datetime.now(UTC),
    )


def _estimate(usd: str, tokens: int = 200) -> BudgetEstimate:
    return BudgetEstimate(usd=Decimal(usd), tokens=tokens)


async def _hold(
    tenant: SeededUsageTenant, request: Mapping[str, float] | None = None
) -> BudgetHold | None:
    """Hold a priced call: 400 prompt bytes and 100 output tokens are $0.30 and 200 tokens."""
    return await hold_llm_call(
        _call(tenant),
        catalog_id=tenant.priced_catalog_id,
        model_provider="anthropic",
        model_name=f"claude-priced-{tenant.org_id.hex[:8]}",
        input_bytes=400,
        request=request or {"max_tokens": 100},
        endpoint="/v1/chat/completions",
    )


async def _add_budget(
    tenant: SeededUsageTenant,
    scope_type: AgentUsageScope,
    *,
    cap_usd: str | None = None,
    cap_tokens: int | None = None,
    period: AgentUsagePeriod = AgentUsagePeriod.CUMULATIVE,
    scope_id: uuid.UUID | None = None,
) -> uuid.UUID:
    scope_ids = {
        AgentUsageScope.ORGANIZATION: tenant.org_id,
        AgentUsageScope.WORKSPACE: tenant.ws1_id,
        AgentUsageScope.SESSION: tenant.root_session_id,
        AgentUsageScope.AGENT_PRESET: tenant.preset_id,
    }
    org_level = scope_type in (
        AgentUsageScope.ORGANIZATION,
        AgentUsageScope.CREDENTIAL,
    )
    budget = AgentBudget(
        organization_id=tenant.org_id,
        workspace_id=None if org_level else tenant.ws1_id,
        scope_type=scope_type.value,
        scope_id=scope_id or scope_ids[scope_type],
        period=period.value,
        cap_usd=Decimal(cap_usd) if cap_usd else None,
        cap_tokens=cap_tokens,
    )
    async with tenant.sessions() as session:
        session.add(budget)
        await session.commit()
    return budget.id


async def _spend(tenant: SeededUsageTenant, call: BudgetCall) -> None:
    """Record the call's ledger row, as the gateway or proxy would after it succeeds."""
    await record_llm_usage(
        _attribution(tenant),
        service_id="tracecat-llm-gateway",
        target=LLMCallTarget(
            model_provider="anthropic",
            model_name="claude-priced",
            catalog_id=tenant.priced_catalog_id,
            credential_id=call.credential_id,
        ),
        usage=SPEND,
        call_id=call.call_id,
        created_at=call.created_at,
    )


async def _balances(tenant: SeededUsageTenant) -> dict[uuid.UUID, tuple[Decimal, int]]:
    async with tenant.sessions() as session:
        rows = await session.scalars(
            sa.select(AgentBudgetBalance).where(
                AgentBudgetBalance.organization_id == tenant.org_id
            )
        )
        return {row.budget_id: (row.reserved_usd, row.reserved_tokens) for row in rows}


async def _reservations(tenant: SeededUsageTenant) -> list[AgentBudgetReservation]:
    async with tenant.sessions() as session:
        rows = await session.scalars(
            sa.select(AgentBudgetReservation).where(
                AgentBudgetReservation.organization_id == tenant.org_id
            )
        )
        return list(rows)


async def _counter_usd(tenant: SeededUsageTenant) -> Decimal:
    async with tenant.sessions() as session:
        cost = await session.scalar(
            sa.select(sa.func.sum(AgentUsageCounter.cost_usd)).where(
                AgentUsageCounter.organization_id == tenant.org_id,
                AgentUsageCounter.scope_type == AgentUsageScope.ORGANIZATION.value,
            )
        )
        return cost or Decimal(0)


async def _expire_all(tenant: SeededUsageTenant) -> None:
    async with tenant.sessions() as session:
        await session.execute(
            sa.update(AgentBudgetReservation)
            .where(AgentBudgetReservation.organization_id == tenant.org_id)
            .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        await session.commit()


async def test_no_enabled_budget_writes_nothing(tenant: SeededUsageTenant) -> None:
    assert await reserve_llm_call(_call(tenant), _estimate("5")) is False
    # A budget that covers another session is not this call's.
    await _add_budget(
        tenant, AgentUsageScope.SESSION, cap_usd="1", scope_id=tenant.child_session_id
    )
    assert await _hold(tenant) is None
    assert await _balances(tenant) == {}
    assert await _reservations(tenant) == []


async def test_same_call_id_reserves_once(tenant: SeededUsageTenant) -> None:
    org = await _add_budget(tenant, AgentUsageScope.ORGANIZATION, cap_usd="10")
    session = await _add_budget(tenant, AgentUsageScope.SESSION, cap_tokens=10_000)
    call = _call(tenant)

    assert await reserve_llm_call(call, _estimate("0.30")) is True
    assert await reserve_llm_call(call, _estimate("0.30")) is True

    assert await _balances(tenant) == {
        org: (Decimal("0.30"), 200),
        session: (Decimal("0.30"), 200),
    }
    assert len(await _reservations(tenant)) == 2


async def test_parallel_calls_near_the_cap_hold_all_budgets_or_none(
    tenant: SeededUsageTenant,
) -> None:
    """Concurrent calls on separate connections never overfill any of several budgets."""
    org = await _add_budget(
        tenant,
        AgentUsageScope.ORGANIZATION,
        cap_usd="1.00",
        period=AgentUsagePeriod.MONTHLY,
    )
    session = await _add_budget(tenant, AgentUsageScope.SESSION, cap_tokens=500)
    calls = [_call(tenant) for _ in range(8)]

    verdicts = await asyncio.gather(
        *(budget_mod._reserve_once(call, _estimate("0.30")) for call in calls)
    )

    # Tokens bind: 2 x 200 fits 500, a third does not; USD alone would allow 3.
    assert sorted(verdicts) == sorted(["ok"] * 2 + ["wait"] * 6)
    assert await _balances(tenant) == {
        org: (Decimal("0.60"), 400),
        session: (Decimal("0.60"), 400),
    }
    held = {r.call_id for r in await _reservations(tenant)}
    assert len(held) == 2


async def test_lone_large_call_is_admitted_and_spent_budget_refuses_at_once(
    tenant: SeededUsageTenant,
) -> None:
    await _add_budget(tenant, AgentUsageScope.ORGANIZATION, cap_usd="1.00")
    spent = _call(tenant)
    await _spend(tenant, spent)
    await drain_usage_pending()

    # Nothing else is held, so a call larger than what is left still runs.
    lone = _call(tenant)
    assert await reserve_llm_call(lone, _estimate("5.00")) is True
    await release_llm_call(lone)

    for _ in range(3):
        await _spend(tenant, _call(tenant))
    await drain_usage_pending()
    assert await _counter_usd(tenant) == SPEND_USD * 4

    started = time.monotonic()
    with pytest.raises(AgentBudgetExceededError, match="out of budget"):
        await reserve_llm_call(_call(tenant), _estimate("0.01"))
    assert time.monotonic() - started < 1


async def test_full_budget_waits_then_admits(tenant: SeededUsageTenant) -> None:
    await _add_budget(tenant, AgentUsageScope.ORGANIZATION, cap_usd="1.00")
    first = _call(tenant)
    assert await reserve_llm_call(first, _estimate("0.60")) is True

    async def release_soon() -> None:
        await asyncio.sleep(0.5)
        await release_llm_call(first)

    started = time.monotonic()
    releaser = asyncio.create_task(release_soon())
    assert await reserve_llm_call(_call(tenant), _estimate("0.60")) is True
    await releaser
    assert time.monotonic() - started >= 0.5


async def test_full_budget_waits_then_refuses(
    tenant: SeededUsageTenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(budget_mod, "_FULL_WAIT_SECONDS", 0.8)
    await _add_budget(tenant, AgentUsageScope.ORGANIZATION, cap_usd="1.00")
    first = _call(tenant)
    assert await reserve_llm_call(first, _estimate("0.60")) is True

    refused = _call(tenant)
    started = time.monotonic()
    with pytest.raises(AgentBudgetExceededError):
        await reserve_llm_call(refused, _estimate("0.60"))
    assert time.monotonic() - started >= 0.8
    assert {r.call_id for r in await _reservations(tenant)} == {first.call_id}


async def test_settle_racing_release_and_expiry_counts_each_call_once(
    tenant: SeededUsageTenant,
) -> None:
    org = await _add_budget(tenant, AgentUsageScope.ORGANIZATION, cap_usd="100")
    sweep = sa.text("SELECT public.sweep_agent_budget_reservations(100)")
    for round_number in range(1, 6):
        call = _call(tenant)
        assert await reserve_llm_call(call, _estimate("0.50")) is True
        await _spend(tenant, call)
        await _expire_all(tenant)

        async def sweep_now() -> None:
            async with tenant.sessions() as session:
                await session.execute(sweep)
                await session.commit()

        await asyncio.gather(
            drain_usage_pending(),
            release_llm_call(call),
            sweep_now(),
        )
        await drain_usage_pending()

        assert await _reservations(tenant) == []
        assert await _balances(tenant) == {org: (Decimal(0), 0)}
        assert await _counter_usd(tenant) == SPEND_USD * round_number


async def test_crashed_call_hold_lapses_and_late_usage_still_counts(
    tenant: SeededUsageTenant,
) -> None:
    org = await _add_budget(tenant, AgentUsageScope.ORGANIZATION, cap_usd="1.00")
    crashed = _call(tenant)
    assert await reserve_llm_call(crashed, _estimate("0.90")) is True

    await _expire_all(tenant)
    await drain_usage_pending()
    assert await _reservations(tenant) == []
    assert await _balances(tenant) == {org: (Decimal(0), 0)}

    # The call finished after its hold lapsed: its spend lands, nothing goes negative.
    await _spend(tenant, crashed)
    await drain_usage_pending()
    assert await _counter_usd(tenant) == SPEND_USD
    assert await _balances(tenant) == {org: (Decimal(0), 0)}


async def test_running_call_extends_its_hold_until_it_ends(
    tenant: SeededUsageTenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(budget_mod, "_EXTEND_EVERY_SECONDS", 0.2)
    monkeypatch.setattr(budget_mod, "RESERVATION_TTL_SECONDS", 1)
    await _add_budget(tenant, AgentUsageScope.ORGANIZATION, cap_usd="1.00")
    finished = asyncio.Event()

    async def running_call() -> BudgetHold | None:
        hold = await _hold(tenant)
        await finished.wait()
        return hold

    call = asyncio.create_task(running_call())
    # Well past the 1 s TTL, the hold is still there and not yet expired.
    await asyncio.sleep(2.5)
    await drain_usage_pending()
    [reservation] = await _reservations(tenant)
    assert reservation.expires_at > datetime.now(UTC)

    finished.set()
    hold = await call
    assert hold is not None
    await asyncio.sleep(1.5)
    await drain_usage_pending()
    assert await _reservations(tenant) == []
    await hold.end()


async def test_hold_released_on_end_unless_usage_or_expiry_will_settle_it(
    tenant: SeededUsageTenant,
) -> None:
    await _add_budget(tenant, AgentUsageScope.ORGANIZATION, cap_usd="1.00")
    failed = await _hold(tenant)
    assert failed is not None
    failed.keep_for_usage(LLMUsage())
    await failed.end()
    assert await _reservations(tenant) == []

    succeeded = await _hold(tenant)
    assert succeeded is not None
    succeeded.keep_for_usage(SPEND)
    await succeeded.end()
    [held] = await _reservations(tenant)
    assert held.call_id == succeeded.call.call_id
    assert (held.reserved_usd, held.reserved_tokens) == (Decimal("0.30"), 200)
    await _spend(tenant, succeeded.call)
    await drain_usage_pending()
    assert await _reservations(tenant) == []

    cut_off = await _hold(tenant)
    assert cut_off is not None
    cut_off.keep_until_expiry()
    await cut_off.end()
    [lapsing] = await _reservations(tenant)
    assert lapsing.call_id == cut_off.call.call_id


def test_estimate_prices_each_token_at_its_dearest_rate() -> None:
    facts = CatalogModelFacts(
        price_rates={
            "input_cost_per_token": 0.001,
            "output_cost_per_token": 0.002,
            "output_cost_per_reasoning_token": 0.01,
            "cache_creation_input_token_cost": 0.005,
            "cache_read_input_token_cost": 0.008,
        }
    )
    estimate = budget_mod.estimate_llm_call(
        facts,
        priced=True,
        input_bytes=400,
        request={"max_tokens": 100},
        endpoint="/v1/chat/completions",
    )
    # 100 input tokens as cache reads ($0.80) and 100 output as reasoning ($1.00).
    assert estimate == BudgetEstimate(usd=Decimal("1.8"), tokens=200)


@pytest.mark.parametrize(
    ("request_body", "output_tokens"),
    [
        # Ollama's -1 lifts the limit, so the model's own maximum counts.
        ({"max_tokens": 1, "num_predict": -1}, 500),
        ({"max_tokens": float("inf")}, 500),
        ({"max_tokens": 10**400, "n": 10**400}, 2**31 - 1),
        # Only the endpoint's own limit lowers the hold; other keys only raise it.
        ({"maxTokens": 1}, 500),
        ({"max_output_tokens": 1}, 500),
        ({"max_tokens": 1, "maxTokens": 100}, 100),
        ({"max_tokens": 1, "maxTokenCount": 100}, 100),
        ({"max_tokens": 1, "max_gen_len": 100}, 100),
        ({"max_tokens": "1"}, 500),
        ({"max_tokens": 10, "n": "16"}, 160),
        ({"max_tokens": 10, "n": "many"}, 10),
    ],
)
def test_estimate_treats_unbounded_or_huge_limits_safely(
    request_body: dict[str, object], output_tokens: int
) -> None:
    estimate = budget_mod.estimate_llm_call(
        CatalogModelFacts(max_output_tokens=500),
        priced=False,
        input_bytes=400,
        request=request_body,
        endpoint="/v1/chat/completions",
    )
    assert estimate == BudgetEstimate(usd=Decimal(0), tokens=100 + output_tokens)


def test_estimate_lowers_only_by_the_endpoints_own_limit() -> None:
    def output_tokens(endpoint: str) -> int:
        estimate = budget_mod.estimate_llm_call(
            CatalogModelFacts(max_output_tokens=500),
            priced=False,
            input_bytes=400,
            request={"max_output_tokens": 10},
            endpoint=endpoint,
        )
        return estimate.tokens - 100

    assert output_tokens("/v1/responses") == 10
    assert output_tokens("/v1/chat/completions") == 500
    assert output_tokens("/v1/embeddings") == 500


def test_estimate_holds_every_prompt_in_a_completion_batch() -> None:
    def output_tokens(prompt: object, endpoint: str = "/v1/completions") -> int:
        estimate = budget_mod.estimate_llm_call(
            CatalogModelFacts(max_output_tokens=500),
            priced=False,
            input_bytes=400,
            request={"prompt": prompt, "max_tokens": 10, "n": 2},
            endpoint=endpoint,
        )
        return estimate.tokens - 100

    assert output_tokens(["hello", "world", "again"]) == 60
    assert output_tokens([[1, 2], [3]]) == 40
    assert output_tokens([1, 2, 3]) == 20
    assert output_tokens("hello") == 20
    assert output_tokens([]) == 20
    assert output_tokens(["hello", "world"], "/v1/chat/completions") == 20


async def test_estimate_holds_every_completion_the_provider_bills(
    tenant: SeededUsageTenant,
) -> None:
    org = await _add_budget(tenant, AgentUsageScope.ORGANIZATION, cap_tokens=10_000)
    for request in (
        {"max_tokens": 100, "n": 3},
        {"max_tokens": 100, "best_of": 3, "n": 1},
        # Providers may honour the larger limit or a Gemini candidate count.
        {"max_tokens": 1, "max_completion_tokens": 100, "candidate_count": 3},
        {"max_completion_tokens": 100.0, "candidateCount": 3},
        {"max_tokens": 1, "maxOutputTokens": 100, "n": 3},
        {"max_tokens": 1, "maxTokens": 100, "n": 3},
        {"max_tokens": 100, "n": 3, "candidate_count": 0},
    ):
        hold = await _hold(tenant, request)
        assert hold is not None
        [(usd, tokens)] = (await _balances(tenant)).values()
        assert (tokens, usd) == (400, Decimal("0.70"))
        await hold.end()
    assert await _balances(tenant) == {org: (Decimal(0), 0)}


async def test_settle_during_cap_edit_neither_misses_nor_double_counts(
    tenant: SeededUsageTenant,
) -> None:
    """A reservation racing an open rollup sees the call in exactly one place."""
    budget_id = await _add_budget(tenant, AgentUsageScope.ORGANIZATION, cap_usd="5")
    settling = _call(tenant)
    assert await reserve_llm_call(settling, _estimate("0.80")) is True
    small = _call(tenant)
    assert await reserve_llm_call(small, _estimate("0.01")) is True
    await _spend(tenant, settling)

    async with tenant.sessions() as rollup_session:
        await rollup_session.execute(
            sa.text("SELECT set_config('app.rls_bypass', 'on', true)")
        )
        assert await rollup_mod.rollup_usage_pending_batch(rollup_session) >= 1
        # Mid-rollup, the cap drops to $1.00 in another transaction.
        async with tenant.sessions() as editor:
            await editor.execute(
                sa.update(AgentBudget)
                .where(AgentBudget.id == budget_id)
                .values(cap_usd=Decimal("1.00"))
            )
            await editor.commit()
        # This call blocks on the balance row until the rollup commits.
        fits = asyncio.create_task(
            budget_mod._reserve_once(_call(tenant), _estimate("0.60"))
        )
        await asyncio.sleep(0.3)
        assert not fits.done()
        await rollup_session.commit()

    # spent 0.30 + held 0.01 + 0.60 fits $1.00; double counting would add 0.80.
    assert await fits == "ok"
    # spent 0.30 + held 0.61 + 0.75 does not; missing the spend would admit it.
    assert await budget_mod._reserve_once(_call(tenant), _estimate("0.75")) == "wait"


async def test_period_rollover_during_a_rollup_settles_the_old_month(
    tenant: SeededUsageTenant,
) -> None:
    budget_id = await _add_budget(
        tenant,
        AgentUsageScope.ORGANIZATION,
        cap_usd="1.00",
        period=AgentUsagePeriod.MONTHLY,
    )
    now = datetime.now(UTC)
    this_month = now.date().replace(day=1)
    last_month = (this_month - timedelta(days=1)).replace(day=1)
    old = _call(
        tenant, created_at=datetime.combine(last_month, datetime.min.time(), UTC)
    )
    assert await reserve_llm_call(old, _estimate("0.90")) is True
    await _spend(tenant, old)

    # The new month's call ignores last month's hold and spend.
    new = _call(tenant, created_at=now)
    verdict, _ = await asyncio.gather(
        budget_mod._reserve_once(new, _estimate("0.90")),
        drain_usage_pending(),
    )
    assert verdict == "ok"
    await drain_usage_pending()

    async with tenant.sessions() as session:
        balances = {
            row.period_start: (row.reserved_usd, row.reserved_tokens)
            for row in await session.scalars(
                sa.select(AgentBudgetBalance).where(
                    AgentBudgetBalance.budget_id == budget_id
                )
            )
        }
    assert balances == {
        last_month: (Decimal(0), 0),
        this_month: (Decimal("0.90"), 200),
    }
    assert date(1970, 1, 1) not in balances


async def test_new_budget_is_seen_on_the_next_call(tenant: SeededUsageTenant) -> None:
    assert await reserve_llm_call(_call(tenant), _estimate("0.30")) is False
    await _add_budget(tenant, AgentUsageScope.WORKSPACE, cap_usd="1.00")
    assert await reserve_llm_call(_call(tenant), _estimate("0.30")) is True


async def test_unreadable_budgets_block_unless_recently_confirmed_empty(
    tenant: SeededUsageTenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = _call(tenant)
    real_tenant_scalar = budget_mod._tenant_scalar
    database_down = True

    async def tenant_scalar(
        statement: sa.TextClause, call: BudgetCall, **params: object
    ) -> object:
        if database_down:
            raise OSError("connection refused")
        return await real_tenant_scalar(statement, call, **params)

    monkeypatch.setattr(budget_mod, "_tenant_scalar", tenant_scalar)
    with pytest.raises(AgentBudgetUnavailableError, match="retry shortly"):
        await reserve_llm_call(call, _estimate("0.30"))

    # Confirmed empty within the last 60 s: the outage admits the call.
    database_down = False
    assert await reserve_llm_call(call, _estimate("0.30")) is False
    database_down = True
    assert await reserve_llm_call(call, _estimate("0.30")) is False

    # The memory lapses with its TTL.
    monkeypatch.setattr(budget_mod, "_confirmed_empty", Cache(Cache.MEMORY, ttl=0.1))
    database_down = False
    assert await reserve_llm_call(call, _estimate("0.30")) is False
    database_down = True
    await asyncio.sleep(0.2)
    with pytest.raises(AgentBudgetUnavailableError):
        await reserve_llm_call(call, _estimate("0.30"))


async def test_pool_timeout_blocks_and_never_stops_the_keeper(
    tenant: SeededUsageTenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(budget_mod, "_EXTEND_EVERY_SECONDS", 0.1)
    await _add_budget(tenant, AgentUsageScope.ORGANIZATION, cap_usd="1.00")
    hold = await _hold(tenant)
    assert hold is not None
    engine = budget_mod.get_async_engine()

    class ExhaustedPool:
        def connect(self) -> object:
            raise SQLAlchemyTimeoutError("QueuePool limit reached")

    monkeypatch.setattr(budget_mod, "get_async_engine", ExhaustedPool)
    with pytest.raises(AgentBudgetUnavailableError):
        await reserve_llm_call(_call(tenant), _estimate("0.30"))
    await asyncio.sleep(0.3)
    assert not hold._keeper.done()

    monkeypatch.setattr(budget_mod, "get_async_engine", lambda: engine)
    await hold.end()
    assert await _reservations(tenant) == []


async def test_unreadable_model_facts_follow_the_outage_rule(
    tenant: SeededUsageTenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def facts_down(**kwargs: object) -> list[CatalogModelFacts]:
        raise SQLAlchemyTimeoutError("QueuePool limit reached")

    await _add_budget(tenant, AgentUsageScope.ORGANIZATION, cap_usd="1.00")
    monkeypatch.setattr(budget_mod, "load_selected_model_facts", facts_down)
    with pytest.raises(AgentBudgetUnavailableError):
        await _hold(tenant)
    assert await _reservations(tenant) == []

    # A tenant confirmed budget-less in the last 60 s is admitted.
    call = _call(tenant)
    await budget_mod._confirmed_empty.set(
        f"{call.organization_id}:{call.workspace_id}", True
    )
    assert await _hold(tenant) is None


async def test_transient_errors_are_retried_before_blocking(
    tenant: SeededUsageTenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _add_budget(tenant, AgentUsageScope.ORGANIZATION, cap_usd="1.00")
    engine = budget_mod.get_async_engine()
    failures = 0

    class FlakyEngine:
        def connect(self) -> object:
            nonlocal failures
            if failures < 2:
                failures += 1
                raise OSError("connection reset")
            return engine.connect()

    monkeypatch.setattr(budget_mod, "get_async_engine", FlakyEngine)
    assert await reserve_llm_call(_call(tenant), _estimate("0.30")) is True
    assert failures == 2


async def test_a_non_transient_error_blocks_without_retry(
    tenant: SeededUsageTenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    other_workspace = BudgetCall(
        organization_id=tenant.org_id,
        workspace_id=WorkspaceID(str(uuid.uuid4())),
        session_id=tenant.root_session_id,
        root_session_id=tenant.root_session_id,
        root_preset_id=None,
        credential_id=None,
        call_id=uuid.uuid4(),
        created_at=datetime.now(UTC),
    )
    engine = budget_mod.get_async_engine()
    connections = 0

    class CountingEngine:
        def connect(self) -> object:
            nonlocal connections
            connections += 1
            return engine.connect()

    monkeypatch.setattr(budget_mod, "get_async_engine", CountingEngine)
    # A workspace outside the call's org is refused by the database, never retried.
    with pytest.raises(AgentBudgetUnavailableError) as raised:
        await reserve_llm_call(other_workspace, _estimate("0.30"))
    assert "outside its organization" in str(raised.value.__cause__)
    assert connections == 1


@asynccontextmanager
async def _direct_proxy(
    tenant: SeededUsageTenant,
    handler: Callable[[httpx.Request], httpx.Response],
    errors: list[LLMProxyError] | None = None,
) -> AsyncIterator[httpx.AsyncClient]:
    """A socket proxy whose one direct route answers from ``handler``."""
    plan = LLMRoutingPlan(
        managed_route=LLMRoute(
            base_url="http://managed.test", model_provider="ollama", mode="managed"
        ),
        direct_routes={
            "ollama/root-model": LLMRoute(
                base_url="http://upstream.test",
                model_provider="ollama",
                upstream_model_name="root-model",
                mode="direct",
                preset_id=tenant.preset_id,
                authorization="Bearer synthetic-key",
            )
        },
    )
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with tempfile.TemporaryDirectory(prefix="llm-budget-", dir="/tmp") as sock_dir:
        socket_path = Path(sock_dir) / "llm.sock"
        proxy = LLMSocketProxy(
            socket_path=socket_path,
            routing_plan=plan,
            usage_recorder=LLMUsageRecorder(_attribution(tenant), subagent_presets={}),
            on_error=errors.append if errors is not None else None,
        )
        try:
            await proxy.start()
            proxy._client = upstream
            proxy._direct_client = upstream
            transport = httpx.AsyncHTTPTransport(uds=str(socket_path))
            async with httpx.AsyncClient(transport=transport) as client:
                yield client
        finally:
            await proxy.stop()
            await upstream.aclose()


async def test_direct_proxy_call_refused_without_reaching_the_provider(
    tenant: SeededUsageTenant,
) -> None:
    await _add_budget(tenant, AgentUsageScope.ORGANIZATION, cap_usd="0.10")
    await _spend(tenant, _call(tenant))
    await drain_usage_pending()
    upstream_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal upstream_calls
        upstream_calls += 1
        return httpx.Response(200, json={"usage": {"input_tokens": 1}})

    async with _direct_proxy(tenant, handler) as client:
        response = await client.post(
            "http://llm/v1/messages",
            json={"model": "ollama/root-model", "messages": [], "max_tokens": 100},
        )

    assert response.status_code == 429
    # SDK clients, the Claude Code CLI among them, do not retry a refusal.
    assert response.headers["x-should-retry"] == "false"
    error = response.json()["error"]
    assert error["type"] == "budget_exceeded"
    # The Pi runtime treats "out of budget" as final and does not retry it.
    assert "out of budget" in error["message"]
    assert upstream_calls == 0


async def test_direct_proxy_call_blocked_retryably_when_budgets_are_unreadable(
    tenant: SeededUsageTenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _add_budget(tenant, AgentUsageScope.ORGANIZATION, cap_usd="100")

    async def tenant_scalar(*args: object, **kwargs: object) -> object:
        raise OSError("connection refused")

    monkeypatch.setattr(budget_mod, "_tenant_scalar", tenant_scalar)
    errors: list[LLMProxyError] = []
    async with _direct_proxy(tenant, lambda _: httpx.Response(200), errors) as client:
        response = await client.post(
            "http://llm/v1/messages",
            json={"model": "ollama/root-model", "messages": [], "max_tokens": 100},
        )

    assert response.status_code == 503
    assert "x-should-retry" not in response.headers
    assert response.json()["error"]["type"] == "tracecat_llm_budget_unavailable"
    [error] = errors
    assert error.classification.kind is RuntimeErrorKind.AGENT_LLM_BUDGET_UNAVAILABLE


async def test_direct_proxy_call_keeps_its_hold_for_usage_and_releases_on_failure(
    tenant: SeededUsageTenant,
) -> None:
    await _add_budget(tenant, AgentUsageScope.ORGANIZATION, cap_usd="100")
    status = 200

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status,
            headers={"content-type": "application/json"},
            content=orjson.dumps(
                {
                    "id": "msg",
                    "type": "message",
                    "usage": {"input_tokens": 100, "output_tokens": 100},
                }
            ),
        )

    async with _direct_proxy(tenant, handler) as client:
        response = await client.post(
            "http://llm/v1/messages",
            json={"model": "ollama/root-model", "messages": [], "max_tokens": 100},
        )
        assert response.status_code == 200
        assert len(await _reservations(tenant)) == 1

        status = 500
        failed = await client.post(
            "http://llm/v1/messages",
            json={"model": "ollama/root-model", "messages": [], "max_tokens": 100},
        )
        assert failed.status_code == 500
        # The proxy releases the failed call's hold after it answers.
        for _ in range(50):
            if len(await _reservations(tenant)) == 1:
                break
            await asyncio.sleep(0.05)
        assert len(await _reservations(tenant)) == 1


def _gateway_metadata(tenant: SeededUsageTenant) -> dict[str, Any]:
    return {
        "workspace_id": str(tenant.ws1_id),
        "organization_id": str(tenant.org_id),
        "session_id": str(tenant.root_session_id),
        "usage": {
            "root_session_id": str(tenant.root_session_id),
            "root_preset_id": str(tenant.preset_id),
        },
    }


async def _gateway_hold(
    tenant: SeededUsageTenant, call_id: uuid.UUID, logging_obj: object = None
) -> None:
    await gateway_budget_mod.hold_gateway_call(
        BudgetCall.for_attribution(
            _attribution(tenant),
            credential_id=None,
            call_id=call_id,
            created_at=datetime.now(UTC),
        ),
        {"messages": [], "max_tokens": 100, "litellm_logging_obj": logging_obj},
        "acompletion",
        catalog_id=tenant.priced_catalog_id,
        model_provider="anthropic",
        model_name=f"claude-priced-{tenant.org_id.hex[:8]}",
    )


@pytest.mark.parametrize(
    ("call_type", "endpoint"),
    [
        ("acompletion", "/v1/chat/completions"),
        ("atext_completion", "/v1/completions"),
        ("aresponses", "/v1/responses"),
        ("anthropic_messages", "/v1/messages"),
        ("acompact_responses", ""),
    ],
)
async def test_gateway_hold_names_the_endpoint_of_its_call_type(
    monkeypatch: pytest.MonkeyPatch, call_type: CallTypesLiteral, endpoint: str
) -> None:
    endpoints: list[str] = []

    async def hold(*_: object, endpoint: str, **__: object) -> None:
        endpoints.append(endpoint)

    monkeypatch.setattr(gateway_budget_mod, "hold_llm_call", hold)
    await gateway_budget_mod.hold_gateway_call(
        cast(BudgetCall, None),
        {"messages": []},
        call_type,
        catalog_id=None,
        model_provider="anthropic",
        model_name="m",
    )
    assert endpoints == [endpoint]


async def test_gateway_refusal_and_failure_release(
    tenant: SeededUsageTenant,
) -> None:
    await _add_budget(tenant, AgentUsageScope.ORGANIZATION, cap_usd="1.00")
    metadata = _gateway_metadata(tenant)
    held = uuid.uuid4()
    await _gateway_hold(tenant, held)
    [reservation] = await _reservations(tenant)
    # 100 output tokens at $0.002, plus a few input tokens at $0.001.
    assert Decimal("0.2") < reservation.reserved_usd < Decimal("0.25")

    for _ in range(4):
        await _spend(tenant, _call(tenant))
    await drain_usage_pending()
    with pytest.raises(ProxyException) as refused:
        await gateway_budget_mod.hold_gateway_call(
            _call(tenant),
            {"messages": []},
            "acompletion",
            catalog_id=None,
            model_provider="anthropic",
            model_name="claude-priced",
        )
    assert (refused.value.type, refused.value.code) == ("budget_exceeded", "429")

    # A client-planted usage route neither breaks the hook nor releases a hold.
    await gateway_mod.TracecatCallbackHandler().async_post_call_failure_hook(
        request_data={"metadata": {"tracecat_usage_route": {"call_id": "planted"}}},
        original_exception=refused.value,
        user_api_key_dict=UserAPIKeyAuth(api_key="llm-token", metadata=metadata),
    )
    assert orjson.loads(refused.value.message)["error"]["type"] == "budget_exceeded"
    assert len(await _reservations(tenant)) == 1

    await gateway_mod.TracecatCallbackHandler().async_post_call_failure_hook(
        request_data={
            "metadata": {"tracecat_usage_route": {"call_id": str(held)}},
        },
        original_exception=RuntimeError("provider failed"),
        user_api_key_dict=UserAPIKeyAuth(api_key="llm-token", metadata=metadata),
    )
    assert await _reservations(tenant) == []


async def test_passthrough_completion_refused_before_the_provider_call(
    tenant: SeededUsageTenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _add_budget(tenant, AgentUsageScope.WORKSPACE, cap_tokens=100)
    await _spend(tenant, _call(tenant))
    await drain_usage_pending()
    provider = AsyncMock()
    monkeypatch.setattr(llm_mod, "_call_passthrough", provider)

    with pytest.raises(llm_mod.LLMCompletionError, match="out of budget"):
        await llm_mod.complete_with_target(
            target=llm_mod.ResolvedCompletionTarget(
                model_name="local-model",
                model_provider="ollama",
                catalog_id=None,
                passthrough=True,
                base_url="http://upstream.test",
            ),
            prompt="Title this",
            system_prompt="Be brief",
            role=tenant.org_admin,
            agent_session_id=tenant.root_session_id,
        )
    provider.assert_not_awaited()


@pytest.mark.parametrize(
    ("failure", "held"),
    [
        pytest.param(None, True, id="timed-out"),
        pytest.param(httpx.ReadError("dropped"), True, id="read-dropped"),
        pytest.param(httpx.ConnectError("refused"), False, id="never-sent"),
    ],
)
async def test_passthrough_completion_left_unanswered_keeps_its_hold(
    tenant: SeededUsageTenant,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception | None,
    held: bool,
) -> None:
    await _add_budget(tenant, AgentUsageScope.WORKSPACE, cap_tokens=100_000)

    async def provider(**_: object) -> None:
        if failure is not None:
            raise failure
        await asyncio.Event().wait()

    monkeypatch.setattr(llm_mod, "_call_passthrough", provider)

    with pytest.raises(llm_mod.LLMCompletionError):
        await llm_mod.complete_with_target(
            target=llm_mod.ResolvedCompletionTarget(
                model_name="local-model",
                model_provider="ollama",
                catalog_id=None,
                passthrough=True,
                base_url="http://upstream.test",
            ),
            prompt="Title this",
            system_prompt="Be brief",
            role=tenant.org_admin,
            agent_session_id=tenant.root_session_id,
            timeout_seconds=0.05,
        )
    assert len(await _reservations(tenant)) == int(held)


async def test_gateway_hold_waits_for_the_success_log_even_after_a_disconnect(
    tenant: SeededUsageTenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _add_budget(tenant, AgentUsageScope.ORGANIZATION, cap_usd="1.00")
    # LiteLLM's logging worker allows each log this long once it runs.
    monkeypatch.setattr(
        gateway_budget_mod, "LOGGING_WORKER_MAX_TIME_PER_COROUTINE", 0.5
    )
    handler = gateway_mod.TracecatCallbackHandler()

    async def request(call_id: uuid.UUID, *, client_left: bool) -> None:
        logging_obj = Logging(
            model="claude-priced",
            messages=[],
            stream=True,
            call_type="anthropic_messages",
            start_time=datetime.now(),
            litellm_call_id=str(call_id),
            function_id="test",
        )
        await _gateway_hold(tenant, call_id, logging_obj)
        if client_left:
            # LiteLLM marks the disconnect in the request's stream cleanup.
            logging_obj.model_call_details["metadata"] = {"client_disconnected": True}

    async def success_log(call_id: uuid.UUID, usage_object: dict[str, int]) -> None:
        await handler.async_log_success_event(
            kwargs={
                "litellm_params": {
                    "metadata": {
                        "user_api_key_metadata": _gateway_metadata(tenant),
                        "tracecat_usage_route": {
                            "provider": "anthropic",
                            "catalog_id": str(tenant.priced_catalog_id),
                            "model_name": "claude-priced",
                            "credential_id": None,
                            "call_id": str(call_id),
                            "created_at": datetime.now(UTC).isoformat(),
                        },
                    }
                },
                "standard_logging_object": {"metadata": {"usage_object": usage_object}},
            },
            response_obj=None,
            start_time=None,
            end_time=None,
        )

    async def held_calls() -> set[uuid.UUID]:
        await asyncio.sleep(0.2)
        return {row.call_id for row in await _reservations(tenant)}

    # The client left: a log queued before the request ended may still run.
    unlogged, queued = uuid.uuid4(), uuid.uuid4()
    await asyncio.create_task(request(unlogged, client_left=True))
    await asyncio.create_task(request(queued, client_left=True))
    assert await held_calls() == {unlogged, queued}
    await success_log(queued, {"prompt_tokens": 100, "completion_tokens": 100})
    # After the grace only the call no log settled is released.
    await asyncio.sleep(0.5)
    assert await held_calls() == {queued}
    await drain_usage_pending()
    assert await held_calls() == set()

    # A completed call's success log runs after its request ends.
    empty, spent = uuid.uuid4(), uuid.uuid4()
    await asyncio.create_task(request(empty, client_left=False))
    await asyncio.create_task(request(spent, client_left=False))
    assert await held_calls() == {empty, spent}

    await success_log(empty, {})
    await success_log(spent, {"prompt_tokens": 100, "completion_tokens": 100})
    assert await held_calls() == {spent}
    await drain_usage_pending()
    assert await held_calls() == set()
    assert await _counter_usd(tenant) == 2 * SPEND_USD
