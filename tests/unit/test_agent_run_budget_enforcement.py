"""RunBudget tracking, authoritative refresh, proxy hard stops, and Claude hooks."""

from __future__ import annotations

import asyncio
import importlib
import tempfile
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock

import httpx
import orjson
import pytest
import sqlalchemy as sa
from claude_agent_sdk.types import HookContext, HookInput

from tests.unit.agent_budget_fixtures import seed_budget_tenant
from tracecat.agent.common import config as agent_config_mod
from tracecat.agent.common.exceptions import (
    AgentBudgetExceededError,
    AgentModelUnpricedError,
)
from tracecat.agent.common.protocol import RuntimeInitPayload
from tracecat.agent.common.types import SandboxAgentConfig
from tracecat.agent.llm import (
    LLMCompletionError,
    ResolvedCompletionTarget,
    complete_with_target,
)
from tracecat.agent.runtime.claude_code.runtime import ClaudeAgentRuntime
from tracecat.agent.sandbox.llm_proxy import (
    LLMProxyError,
    LLMRoute,
    LLMRoutingPlan,
    LLMSocketProxy,
)
from tracecat.agent.usage import budget as budget_mod
from tracecat.agent.usage.budget import (
    RUN_BUDGET_SYSTEM_PROMPT,
    SOFT_BUDGET_EXHAUSTED_MESSAGE,
    BudgetedAgent,
    RunBudget,
    build_run_budget,
)
from tracecat.agent.usage.enums import (
    AgentBudgetAuthorLevel,
    AgentBudgetPeriod,
    AgentBudgetScope,
)
from tracecat.agent.usage.rollup import drain_usage_outbox
from tracecat.agent.usage.types import (
    BudgetCap,
    LLMUsage,
    ModelPrice,
)
from tracecat.db.models import AgentBudget, AgentUsageCounter
from tracecat.runtime.errors import RetryDisposition, RuntimeErrorKind

pytestmark = pytest.mark.anyio


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """No MinIO needed."""
    yield


_PRICE = ModelPrice(
    rates={
        "input_cost_per_token": 0.0001,
        "output_cost_per_token": 0.001,
        "cache_read_input_token_cost": 0.00001,
        "cache_creation_input_token_cost": 0.0001,
    },
)


def _usd_cap(cap_usd: str, *, spent_usd: str = "0") -> BudgetCap:
    return BudgetCap(unit="usd", cap=Decimal(cap_usd), spent=Decimal(spent_usd))


def _token_cap(cap_tokens: int, *, spent_tokens: int = 0) -> BudgetCap:
    return BudgetCap(
        unit="tokens", cap=Decimal(cap_tokens), spent=Decimal(spent_tokens)
    )


def _single_usd_budget(
    cap_usd: str,
    *,
    initial_spent_usd: str = "0",
    root_price: ModelPrice = _PRICE,
    prices_by_model: dict[str, ModelPrice] | None = None,
) -> RunBudget:
    return RunBudget(
        [_usd_cap(cap_usd, spent_usd=initial_spent_usd)],
        root_price=root_price,
        prices_by_model=prices_by_model or {},
        root_model="claude-test",
    )


def test_build_run_budget_fails_closed_for_unpriced_usd_but_allows_token_only() -> None:
    """USD budgets reject unpriced models; token-only budgets allow them."""
    cat_id = uuid.uuid4()
    agents = {"claude-test": BudgetedAgent("claude-test", cat_id)}
    unpriced = {cat_id: ModelPrice(rates=None)}

    with pytest.raises(AgentModelUnpricedError, match="claude-test"):
        build_run_budget(
            [_usd_cap("1.00")],
            root_model="claude-test",
            agents=agents,
            prices=unpriced,
        )

    token_budget = build_run_budget(
        [_token_cap(10_000)],
        root_model="claude-test",
        agents=agents,
        prices=unpriced,
    )
    assert token_budget is not None
    # Five calls of 1,000 tokens each reach 50% with >2 calls still remaining.
    for _ in range(5):
        token_budget.record(
            "claude-test", LLMUsage(input_tokens=800, output_tokens=200)
        )
    assert (
        token_budget.status() == "Budget: 5,000 of 10,000 tokens used; 5,000 remaining."
    )
    assert token_budget.take_directive() == (
        "Half the budget is spent. Plan the rest of the work to fit what remains."
    )


def test_unpriced_message_names_models_without_a_catalog_model() -> None:
    cat_id = uuid.uuid4()
    with pytest.raises(AgentModelUnpricedError) as exc_info:
        build_run_budget(
            [_usd_cap("5.00")],
            root_model="legacy",
            agents={
                "legacy": BudgetedAgent("legacy (claude-haiku-4-5)", None),
                "rateless": BudgetedAgent("rateless", cat_id),
            },
            prices={cat_id: ModelPrice(rates=None)},
        )
    assert str(exc_info.value) == (
        "This run has a USD budget, but these models have no price: rateless; "
        "these models have no price because they have no catalog model: "
        "legacy (claude-haiku-4-5). Pick a priced catalog model or use a token budget."
    )


def test_multi_scope_picks_tightest_and_dual_caps_stop_on_whichever_hits_first() -> (
    None
):
    """Remaining budget reflects the smallest headroom across covering scopes."""
    org_cap = _usd_cap("10.00", spent_usd="9.60")
    ws_cap = _usd_cap("5.00", spent_usd="1.00")
    tok_cap = _token_cap(1000, spent_tokens=900)

    budget = RunBudget(
        [org_cap, ws_cap, tok_cap],
        root_price=_PRICE,
        prices_by_model={"claude-test": _PRICE},
        root_model="claude-test",
    )
    # Tightest USD scope is org ($9.60/$10.00, $0.40 remaining).
    assert "$0.400 remaining" in budget.status()
    assert "900 of 1,000 tokens used" in budget.status()
    assert not budget.is_soft_exhausted

    # Spending 100 tokens hits the token cap first even though USD remains.
    budget.record("claude-test", LLMUsage(input_tokens=100, output_tokens=0))
    assert budget.is_soft_exhausted


@pytest.mark.parametrize(
    "scenario",
    [
        "authoritative-gateway",
        "monthly-rollover-and-clear",
        "concurrent-during-await",
        "token-upgrades-to-usd",
        "unpriced-child-after-usd-refresh",
    ],
)
async def test_refresh_scenarios(
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    """Authoritative refresh handles convergence, rollover/clear, concurrency, and USD upgrades."""
    monkeypatch.setattr(budget_mod, "DEFAULT_SHARED_BUDGET_REFRESH_SECONDS", 0.0)
    if scenario == "authoritative-gateway":

        async def _refresh_gateway() -> list[BudgetCap]:
            return [_usd_cap("1.00", spent_usd="0.50")]

        budget = RunBudget(
            [_usd_cap("1.00", spent_usd="0.40")],
            root_price=_PRICE,
            prices_by_model={"claude-test": _PRICE},
            root_model="claude-test",
            refresh=_refresh_gateway,
        )
        await budget.refresh_if_stale()
        assert "$0.500 of $1.00 used" in budget.status()
        budget.record("claude-test", LLMUsage(output_tokens=100))
        assert "$0.600 of $1.00 used" in budget.status()
        await budget.refresh_if_stale()
        assert "$0.500 of $1.00 used" in budget.status()
        budget.record("claude-test", LLMUsage(output_tokens=50))
        assert "$0.550 of $1.00 used" in budget.status()
        return

    if scenario == "monthly-rollover-and-clear":
        responses: list[list[BudgetCap]] = [[_usd_cap("1.00", spent_usd="0.05")], []]

        async def _refresh_rollover() -> list[BudgetCap]:
            return responses.pop(0)

        budget = RunBudget(
            [_usd_cap("1.00", spent_usd="0.95")],
            root_price=_PRICE,
            prices_by_model={},
            root_model="claude-test",
            refresh=_refresh_rollover,
        )
        budget.record("claude-test", LLMUsage(output_tokens=100))
        assert budget.is_soft_exhausted
        await budget.refresh_if_stale()
        assert "$0.050 of $1.00 used" in budget.status()
        assert not budget.is_soft_exhausted
        await budget.refresh_if_stale()
        assert (
            not budget.has_caps
            and budget.status() == ""
            and budget.take_directive() is None
        )
        budget.check_can_call("claude-test")
        return

    if scenario == "concurrent-during-await":
        holder: list[RunBudget] = []

        async def _refresh_concurrent() -> list[BudgetCap]:
            holder[0].record("claude-test", LLMUsage(output_tokens=100))
            return [
                _usd_cap("1.00", spent_usd="0.10"),
                _token_cap(1000, spent_tokens=100),
            ]

        budget = RunBudget(
            [_usd_cap("1.00"), _token_cap(1000)],
            root_price=_PRICE,
            prices_by_model={},
            root_model="claude-test",
            refresh=_refresh_concurrent,
        )
        holder.append(budget)
        await budget.refresh_if_stale()
        assert "$0.100 of $1.00 used" in budget.status()
        assert "100 of 1,000 tokens used" in budget.status()
        return

    root_cid, child_cid = uuid.uuid4(), uuid.uuid4()

    async def _refresh_adds_usd() -> list[BudgetCap]:
        return [_usd_cap("5.00"), _token_cap(10_000)]

    if scenario == "token-upgrades-to-usd":
        built = build_run_budget(
            [_token_cap(10_000)],
            root_model="anthropic/claude-test",
            agents={"anthropic/claude-test": BudgetedAgent("claude-test", root_cid)},
            prices={root_cid: _PRICE},
            refresh=_refresh_adds_usd,
        )
        assert built is not None
        await built.refresh_if_stale()
        assert "$0.000 of $5.00 used" in built.status()
        built.check_can_call("anthropic/claude-test")
        return

    built = build_run_budget(
        [_token_cap(10_000)],
        root_model="anthropic/claude-test",
        agents={
            "anthropic/claude-test": BudgetedAgent("claude-test", root_cid),
            "custom/unpriced-child": BudgetedAgent("unpriced-child", child_cid),
        },
        prices={
            root_cid: _PRICE,
            child_cid: ModelPrice(rates=None),
        },
        refresh=_refresh_adds_usd,
    )
    assert built is not None
    built.record("custom/unpriced-child", LLMUsage(input_tokens=500, output_tokens=100))
    assert "600 of 10,000 tokens used" in built.status()
    await built.refresh_if_stale()
    built.check_can_call("anthropic/claude-test")
    with pytest.raises(AgentModelUnpricedError, match="no price"):
        built.check_can_call("custom/unpriced-child")


@asynccontextmanager
async def _running_proxy(
    *,
    handler: (
        Callable[[httpx.Request], httpx.Response]
        | Callable[[httpx.Request], Coroutine[None, None, httpx.Response]]
    ),
    routing_plan: LLMRoutingPlan,
    run_budget: RunBudget,
    route_is_direct: bool,
    on_error: Callable[[LLMProxyError], None] | None = None,
    rewrite_tool_use: bool = True,
) -> AsyncIterator[httpx.AsyncClient]:
    upstream_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with tempfile.TemporaryDirectory(prefix="llm-bud-", dir="/tmp") as sock_dir:
        socket_path = Path(sock_dir) / "llm.sock"
        proxy = LLMSocketProxy(
            socket_path=socket_path,
            routing_plan=routing_plan,
            on_error=on_error,
            rewrite_tool_use=rewrite_tool_use,
            run_budget=run_budget,
        )
        await proxy.start()
        if route_is_direct:
            proxy._direct_client = upstream_client
        else:
            assert proxy._client is not None
            await proxy._client.aclose()
            proxy._client = upstream_client
        try:
            async with httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(uds=str(socket_path))
            ) as uds_client:
                yield uds_client
        finally:
            await proxy.stop()
            await upstream_client.aclose()


async def test_direct_route_mid_run_cap_and_unpriced_refusal_through_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct routes start with an empty watcher budget and enforce caps created mid-run."""
    monkeypatch.setattr(budget_mod, "DEFAULT_SHARED_BUDGET_REFRESH_SECONDS", 0.0)
    monkeypatch.setattr(agent_config_mod, "TRACECAT__AGENT_BUDGET_GRACE_RATIO", 0.10)
    root_cid, unpriced_cid = uuid.uuid4(), uuid.uuid4()
    active_caps: list[BudgetCap] = []

    async def refresh() -> list[BudgetCap]:
        return list(active_caps)

    budget = build_run_budget(
        [],
        root_model="custom-priced",
        agents={
            "custom-priced": BudgetedAgent("custom-priced", root_cid),
            "custom-unpriced": BudgetedAgent("custom-unpriced", unpriced_cid),
        },
        prices={
            root_cid: _PRICE,
            unpriced_cid: ModelPrice(rates=None),
        },
        refresh=refresh,
        allow_empty=True,
    )
    assert budget is not None and not budget.has_caps

    upstream_calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal upstream_calls
        upstream_calls += 1
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            content=orjson.dumps(
                {
                    "id": f"msg_{upstream_calls}",
                    "type": "message",
                    "usage": {"input_tokens": 0, "output_tokens": 200},
                }
            ),
        )

    direct_route = LLMRoute(
        base_url="https://direct.example.test",
        mode="direct",
        model_provider="custom",
        authorization="Bearer test",
    )
    plan = LLMRoutingPlan(
        managed_route=LLMRoute(
            base_url="https://managed.example.test",
            mode="managed",
            model_provider="anthropic",
        ),
        direct_routes={"custom-priced": direct_route, "custom-unpriced": direct_route},
    )
    errors: list[LLMProxyError] = []
    async with _running_proxy(
        handler=handler,
        routing_plan=plan,
        run_budget=budget,
        route_is_direct=True,
        on_error=errors.append,
    ) as client:
        r1 = await client.post(
            "http://localhost/v1/messages",
            json={"model": "custom-priced", "messages": []},
        )
        assert r1.status_code == 200

        # Mid-run USD cap created: unpriced direct model fails with 400 model_unpriced.
        active_caps.append(_usd_cap("0.10", spent_usd="0.00"))
        r2 = await client.post(
            "http://localhost/v1/messages",
            json={"model": "custom-unpriced", "messages": []},
        )
        assert r2.status_code == 400
        assert r2.json()["error"]["type"] == "model_unpriced"

        # Once spend crosses cap + 10% grace ($0.11), priced direct calls get 429.
        active_caps[:] = [_usd_cap("0.10", spent_usd="0.20")]
        r3 = await client.post(
            "http://localhost/v1/messages",
            json={"model": "custom-priced", "messages": []},
        )
        assert r3.status_code == 429
        assert r3.json()["error"]["type"] == "budget_exceeded"

    assert upstream_calls == 1
    assert [e.classification.kind for e in errors if e.classification is not None] == [
        RuntimeErrorKind.AGENT_LLM_MODEL_UNPRICED,
    ]


async def test_two_concurrent_large_requests_under_cap_both_proceed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent calls under cap+grace both proceed without reservation or payload rewriting."""
    monkeypatch.setattr(agent_config_mod, "TRACECAT__AGENT_BUDGET_GRACE_RATIO", 0.10)
    seen_bodies: list[dict[str, Any]] = []
    both_in_flight = asyncio.Event()
    started = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal started
        seen_bodies.append(orjson.loads(request.content))
        started += 1
        if started == 2:
            both_in_flight.set()
        await asyncio.wait_for(both_in_flight.wait(), timeout=2.0)
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            content=orjson.dumps(
                {
                    "id": f"msg_{started}",
                    "type": "message",
                    "usage": {"input_tokens": 500, "output_tokens": 10},
                }
            ),
        )

    route = LLMRoute(
        base_url="https://api.example.test",
        mode="managed",
        model_provider="anthropic",
    )
    budget = _single_usd_budget(
        "1.00",
        initial_spent_usd="0.40",
        prices_by_model={"claude-test": _PRICE},
    )
    large_text = "x" * 600_000
    payload = {
        "model": "claude-test",
        "max_tokens": 32000,
        "messages": [{"role": "user", "content": large_text}],
    }
    async with _running_proxy(
        handler=handler,
        routing_plan=LLMRoutingPlan(managed_route=route, direct_routes={}),
        run_budget=budget,
        route_is_direct=False,
        rewrite_tool_use=False,
    ) as uds_client:
        resp1, resp2 = await asyncio.gather(
            uds_client.post("http://localhost/v1/messages", json=payload),
            uds_client.post("http://localhost/v1/messages", json=payload),
        )
        assert resp1.status_code == 200
        assert resp2.status_code == 200
        assert len(seen_bodies) == 2
        # Proxy never rewrites max_tokens or injects caps into payloads.
        assert seen_bodies[0]["max_tokens"] == 32000
        assert seen_bodies[1]["max_tokens"] == 32000


@pytest.mark.parametrize("route_is_direct", [False, True])
async def test_proxy_meters_and_hard_refuses_without_rate_limit_retry(
    monkeypatch: pytest.MonkeyPatch,
    route_is_direct: bool,
) -> None:
    """Both managed and direct routes meter calls and refuse past cap+grace with 429 budget_exceeded."""
    monkeypatch.setattr(agent_config_mod, "TRACECAT__AGENT_BUDGET_GRACE_RATIO", 0.10)
    seen_bodies: list[dict[str, Any]] = []
    errors: list[LLMProxyError] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_bodies.append(orjson.loads(request.content))
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            content=orjson.dumps(
                {
                    "id": "msg_1",
                    "type": "message",
                    "usage": {"input_tokens": 100, "output_tokens": 550},
                }
            ),
        )

    route = LLMRoute(
        base_url="https://api.example.test",
        mode="direct" if route_is_direct else "managed",
        model_provider="anthropic",
    )
    plan = LLMRoutingPlan(
        managed_route=route,
        direct_routes={"claude-test": route} if route_is_direct else {},
    )
    # Cap $0.50, 10% grace -> hard cap $0.55.
    # Call 1 spends 100*0.0001 + 550*0.001 = $0.56 >= $0.55 -> Call 2 is refused!
    budget = _single_usd_budget("0.50", prices_by_model={"claude-test": _PRICE})
    async with _running_proxy(
        handler=handler,
        routing_plan=plan,
        run_budget=budget,
        route_is_direct=route_is_direct,
        on_error=errors.append,
        rewrite_tool_use=False,
    ) as uds_client:
        resp1 = await uds_client.post(
            "http://localhost/v1/messages",
            json={"model": "claude-test", "max_tokens": 10000, "messages": []},
        )
        assert resp1.status_code == 200
        assert len(seen_bodies) == 1
        assert seen_bodies[0]["max_tokens"] == 10000
        assert "$0.560 of $0.500 used" in budget.status()
        assert budget.is_soft_exhausted
        assert budget.is_hard_exhausted

        # Second call is refused immediately at proxy boundary (no upstream hit, no retry).
        resp2 = await uds_client.post(
            "http://localhost/v1/messages",
            json={"model": "claude-test", "max_tokens": 100, "messages": []},
        )
        assert resp2.status_code == 429
        assert "retry-after" not in resp2.headers
        body = resp2.json()
        assert body["error"]["type"] == "budget_exceeded"
        assert len(seen_bodies) == 1
        assert len(errors) == 1
        assert (
            errors[0].classification.kind is RuntimeErrorKind.AGENT_LLM_BUDGET_EXCEEDED
        )
        assert (
            errors[0].classification.retry_disposition is RetryDisposition.NON_RETRYABLE
        )


async def test_claude_runtime_hooks_soft_stop_and_post_tool_context() -> None:
    """ClaudeAgentRuntime shows budget in PostToolUse/Failure and denies tools at 100%."""
    budget = _single_usd_budget("1.00", prices_by_model={"claude-test": _PRICE})

    class _NoopWriter:
        async def write_event(self, event: object) -> None:
            del event

    runtime = ClaudeAgentRuntime(
        cast(Any, _NoopWriter()),
        transport_factory=cast(Any, lambda _opts: None),
        run_budget=budget,
    )
    unbudgeted_runtime = ClaudeAgentRuntime(
        cast(Any, _NoopWriter()),
        transport_factory=cast(Any, lambda _opts: None),
        run_budget=None,
    )

    post_input = cast(
        HookInput, {"hook_event_name": "PostToolUse", "tool_name": "Read"}
    )
    assert (
        await unbudgeted_runtime._post_tool_use_hook(
            post_input, "t1", cast(HookContext, {})
        )
        == {}
    )

    # Five calls of $0.10 reach 50% with >2 calls remaining; duplicate call is deduped.
    for _ in range(5):
        budget.record("claude-test", LLMUsage(output_tokens=100))
    first = cast(
        dict[str, Any],
        await runtime._post_tool_use_hook(post_input, "t1", cast(HookContext, {})),
    )
    ctx = first["hookSpecificOutput"]["additionalContext"]
    assert "Budget: $0.500 of $1.00 used; $0.500 remaining." in ctx
    assert "Half the budget is spent." in ctx
    assert (
        await runtime._post_tool_use_hook(post_input, "t2", cast(HookContext, {})) == {}
    )

    # Subagent PostToolUse gets nothing.
    sub_post = cast(
        HookInput,
        {"hook_event_name": "PostToolUse", "tool_name": "Read", "agent_id": "sub-1"},
    )
    assert (
        await runtime._post_tool_use_hook(sub_post, "t3", cast(HookContext, {})) == {}
    )

    pre_input = cast(
        HookInput,
        {"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {}},
    )
    pre_allowed = cast(
        dict[str, Any],
        await runtime._pre_tool_use_hook(pre_input, "t4", cast(HookContext, {})),
    )
    assert pre_allowed["hookSpecificOutput"]["permissionDecision"] == "allow"

    # Crossing 100% triggers PreToolUse soft-stop denial telling the agent to write its final answer.
    budget.record("claude-test", LLMUsage(output_tokens=500))
    assert budget.is_soft_exhausted
    pre_denied = cast(
        dict[str, Any],
        await runtime._pre_tool_use_hook(pre_input, "t5", cast(HookContext, {})),
    )
    assert pre_denied["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert (
        pre_denied["hookSpecificOutput"]["permissionDecisionReason"]
        == SOFT_BUDGET_EXHAUSTED_MESSAGE
    )

    fail_input = cast(
        HookInput, {"hook_event_name": "PostToolUseFailure", "tool_name": "Read"}
    )
    fail_out = cast(
        dict[str, Any],
        await runtime._post_tool_use_hook(fail_input, "t6", cast(HookContext, {})),
    )
    assert fail_out["hookSpecificOutput"]["hookEventName"] == "PostToolUseFailure"
    assert "nearly spent" in fail_out["hookSpecificOutput"]["additionalContext"]

    init_payload = RuntimeInitPayload(
        session_id=uuid.uuid4(),
        user_prompt="check budget",
        config=SandboxAgentConfig(
            model_name="claude-test",
            model_provider="anthropic",
            instructions="Stay concise.",
        ),
        mcp_auth_token="mcp-tok",
        llm_gateway_auth_token="llm-tok",
    )
    budgeted_opts = runtime._build_options(
        payload=init_payload,
        resume_session_id=None,
        fork_session=False,
        mcp_servers={},
        stdio_mcp_servers={},
        stdio_tools_by_server={},
        agent_definitions=None,
        stderr=lambda _line: None,
    )
    assert isinstance(budgeted_opts.system_prompt, str)
    assert RUN_BUDGET_SYSTEM_PROMPT in budgeted_opts.system_prompt

    unbudgeted_opts = unbudgeted_runtime._build_options(
        payload=init_payload,
        resume_session_id=None,
        fork_session=False,
        mcp_servers={},
        stdio_mcp_servers={},
        stdio_tools_by_server={},
        agent_definitions=None,
        stderr=lambda _line: None,
    )
    assert isinstance(unbudgeted_opts.system_prompt, str)
    assert RUN_BUDGET_SYSTEM_PROMPT not in unbudgeted_opts.system_prompt


async def test_passthrough_run_completion_blocks_before_upstream_call(
    db: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Passthrough completion enforces real DB budgets and unpriced-model checks."""
    del db
    from tracecat.agent import llm as llm_mod

    passthrough_mock = AsyncMock()
    monkeypatch.setattr(llm_mod, "_call_passthrough", passthrough_mock)

    async with seed_budget_tenant(monkeypatch) as tenant:
        async with tenant.sessions() as session:
            session.add(
                AgentBudget(
                    organization_id=tenant.org_id,
                    workspace_id=tenant.ws1_id,
                    scope_type=AgentBudgetScope.SESSION.value,
                    scope_id=tenant.root_session_id,
                    period=AgentBudgetPeriod.CUMULATIVE.value,
                    author_level=AgentBudgetAuthorLevel.ORG.value,
                    cap_usd=Decimal("1.00"),
                    enabled=True,
                )
            )
            session.add(
                AgentUsageCounter(
                    organization_id=tenant.org_id,
                    workspace_id=tenant.ws1_id,
                    scope_type=AgentBudgetScope.SESSION.value,
                    scope_id=tenant.root_session_id,
                    period_start=date(2026, 12, 1),
                    cost_usd=Decimal("1.15"),
                    call_count=1,
                )
            )
            await session.commit()

        with pytest.raises(LLMCompletionError, match="budget exhausted"):
            await complete_with_target(
                target=ResolvedCompletionTarget(
                    model_name="claude-priced",
                    model_provider="anthropic",
                    passthrough=True,
                    base_url="https://example.test/v1",
                    api_key="test-key",
                    catalog_id=tenant.priced_catalog_id,
                    credential_id=None,
                ),
                role=tenant.ws_editor,
                agent_session_id=tenant.root_session_id,
                system_prompt="sys",
                prompt="hi",
            )
        with pytest.raises(AgentModelUnpricedError, match="no price"):
            await complete_with_target(
                target=ResolvedCompletionTarget(
                    model_name="local-unpriced",
                    model_provider="custom",
                    passthrough=True,
                    base_url="https://example.test/v1",
                    api_key="test-key",
                    catalog_id=tenant.unpriced_catalog_id,
                    credential_id=None,
                ),
                role=tenant.ws_editor,
                agent_session_id=tenant.root_session_id,
                system_prompt="sys",
                prompt="hi",
            )
        passthrough_mock.assert_not_awaited()
        from tracecat.agent.session.auto_title import AUTO_TITLE_EXPECTED_ERRORS

        assert issubclass(AgentModelUnpricedError, AUTO_TITLE_EXPECTED_ERRORS)


async def test_lightweight_completion_resolves_session_preset_for_budget_and_recording(
    db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Auto-title / lightweight completions resolve the root session preset for enforcement and counters."""
    del db
    from tracecat.agent.tokens import verify_llm_token

    async with seed_budget_tenant(monkeypatch, preset_on_root=True) as tenant:
        async with tenant.sessions() as session:
            session.add(
                AgentBudget(
                    organization_id=tenant.org_id,
                    workspace_id=tenant.ws1_id,
                    scope_type=AgentBudgetScope.AGENT_PRESET.value,
                    scope_id=tenant.preset_id,
                    period=AgentBudgetPeriod.CUMULATIVE.value,
                    author_level=AgentBudgetAuthorLevel.ORG.value,
                    cap_usd=Decimal("10.00"),
                    enabled=True,
                )
            )
            await session.commit()

        # 1) Managed completion mints token carrying both root_session_id and root_preset_id.
        captured_tokens: list[str] = []

        async def fake_litellm(*, token: str, **_: object) -> str:
            captured_tokens.append(token)
            return "Managed title"

        monkeypatch.setattr("tracecat.agent.llm._call_litellm", fake_litellm)
        await complete_with_target(
            target=ResolvedCompletionTarget(
                model_name="claude-priced",
                model_provider="anthropic",
                passthrough=False,
                catalog_id=tenant.priced_catalog_id,
                credential_id=None,
            ),
            role=tenant.ws_editor,
            agent_session_id=tenant.root_session_id,
            system_prompt="sys",
            prompt="hi",
        )
        assert len(captured_tokens) == 1
        claims = verify_llm_token(captured_tokens[0])
        assert claims.usage.root_session_id == tenant.root_session_id
        assert claims.usage.root_preset_id == tenant.preset_id

        # 2) Direct passthrough completion records usage against the preset counter.
        async def fake_passthrough(**_: object) -> tuple[str, LLMUsage]:
            return "Direct title", LLMUsage(input_tokens=100, output_tokens=50)

        monkeypatch.setattr("tracecat.agent.llm._call_passthrough", fake_passthrough)
        await complete_with_target(
            target=ResolvedCompletionTarget(
                model_name="claude-priced",
                model_provider="anthropic",
                passthrough=True,
                base_url="https://example.test/v1",
                api_key="test-key",
                catalog_id=tenant.priced_catalog_id,
                credential_id=None,
            ),
            role=tenant.ws_editor,
            agent_session_id=tenant.root_session_id,
            system_prompt="sys",
            prompt="hi",
        )
        await drain_usage_outbox()
        async with tenant.sessions() as session:
            preset_cost = await session.scalar(
                sa.select(AgentUsageCounter.cost_usd).where(
                    AgentUsageCounter.organization_id == tenant.org_id,
                    AgentUsageCounter.scope_type == AgentBudgetScope.AGENT_PRESET.value,
                    AgentUsageCounter.scope_id == tenant.preset_id,
                )
            )
            assert preset_cost == Decimal("0.20")

            # 3) Exhaust the preset budget ($0.10 cap vs $0.20 spent) and confirm
            #    passthrough completion is refused before hitting upstream.
            await session.execute(
                sa.update(AgentBudget)
                .where(
                    AgentBudget.organization_id == tenant.org_id,
                    AgentBudget.scope_type == AgentBudgetScope.AGENT_PRESET.value,
                    AgentBudget.scope_id == tenant.preset_id,
                )
                .values(cap_usd=Decimal("0.10"))
            )
            await session.commit()

        passthrough_blocked = AsyncMock(return_value=("nope", None))
        monkeypatch.setattr("tracecat.agent.llm._call_passthrough", passthrough_blocked)
        with pytest.raises(LLMCompletionError, match="budget exhausted"):
            await complete_with_target(
                target=ResolvedCompletionTarget(
                    model_name="claude-priced",
                    model_provider="anthropic",
                    passthrough=True,
                    base_url="https://example.test/v1",
                    api_key="test-key",
                    catalog_id=tenant.priced_catalog_id,
                    credential_id=None,
                ),
                role=tenant.ws_editor,
                agent_session_id=tenant.root_session_id,
                system_prompt="sys",
                prompt="hi",
            )
        passthrough_blocked.assert_not_awaited()


@pytest.mark.parametrize("bad_value", ["-0.1", "nan", "inf", "-inf"])
def test_budget_grace_ratio_rejects_non_finite_and_negative_values(
    monkeypatch: pytest.MonkeyPatch, bad_value: str
) -> None:
    """Startup config rejects negative, NaN, and infinite grace ratios."""
    monkeypatch.setenv("TRACECAT__AGENT_BUDGET_GRACE_RATIO", bad_value)
    try:
        with pytest.raises(ValueError, match="finite non-negative"):
            importlib.reload(agent_config_mod)
    finally:
        monkeypatch.delenv("TRACECAT__AGENT_BUDGET_GRACE_RATIO", raising=False)
        importlib.reload(agent_config_mod)


@pytest.mark.parametrize(
    ("caps", "soft_usage", "hard_delta", "expected_status", "hard_match"),
    [
        pytest.param(
            [_usd_cap("10.00"), _usd_cap("2.00")],
            LLMUsage(output_tokens=2000),
            LLMUsage(output_tokens=250),
            "$2.00",
            "USD",
            id="workspace-tighter",
        ),
        pytest.param(
            [_usd_cap("2.00"), _usd_cap("10.00")],
            LLMUsage(output_tokens=2000),
            LLMUsage(output_tokens=250),
            "$2.00",
            "USD",
            id="org-tighter",
        ),
        pytest.param(
            [_usd_cap("10.00"), _token_cap(500)],
            LLMUsage(input_tokens=500),
            LLMUsage(input_tokens=100),
            "500 tokens",
            "token",
            id="mixed-units",
        ),
    ],
)
def test_run_budget_enforces_duplicate_scope_caps_independently(
    caps: list[BudgetCap],
    soft_usage: LLMUsage,
    hard_delta: LLMUsage,
    expected_status: str,
    hard_match: str,
) -> None:
    """Multiple caps on the same scope/period are checked independently without collapsing."""
    budget = RunBudget(
        caps,
        root_price=_PRICE,
        prices_by_model={"claude": _PRICE},
        root_model="claude",
    )
    budget.record("claude", soft_usage)
    assert budget.is_soft_exhausted is True
    assert expected_status in budget.status()
    budget.record("claude", hard_delta)
    with pytest.raises(AgentBudgetExceededError, match=hard_match):
        budget.check_can_call("claude")
